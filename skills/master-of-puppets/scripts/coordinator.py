#!/usr/bin/env python3
"""Coordinator commands for master-of-puppets: roster, members, streams, ledger,
memory, peer messaging, leases, the host gate, watchers, config and install.
Members use puppet.py. Shared code is in moplib.py.

Configuration (asked once through the skill's first-run setup):
  machine  $DIR/config.json             reserveGiB, reserveCpus, sizeMargin, diskFloorGiB,
                                        diskAlarmGiB, maxSwapouts, swapIntervalS, loadPerCore,
                                        dashboardPort, maxSlots, classes
  project  $DIR/projects/<key>.json     root, baseBranch, mergeMethod, leasesDefault and per
                                        class maxMinutes, peakMode (learn|fixed), defaultGiB,
                                        defaultCpus, samples, cpuSamples
The project key comes from the repository's git common dir, so all worktrees of one
repository share a file; nothing is written into the repository.

Every limit is a number in this config, and coordinator.py enforces it: memory
and core budgets, the size margin, slot caps, settle times, max lease minutes,
swap-outs, load and the disk floor. Never put a limit in `memory`; set it with `config`.

Lease classes are a registry in config.json: any shared action that sessions must
take turns on (builds, local stacks, one browser window, a shared tunnel, a test
database, a device). Leases are optional and machine-wide. Default registry:
  BUILD: builds (incl. setup scripts that build), typecheck, lint/format, test runs, codegen.
  E2E:   starting local servers/stacks and interacting with them.
Each class has a description, defaultGiB and defaultCpus (0 = that budget does not
apply; with both 0 only maxSlots limits it), maxMinutes (0 = no limit) and settle {OTHER: seconds} (after a grant of this class,
OTHER waits that long; E2E settles BUILD for 60 s by default). Names are upper-case.
No lease: a plain dependency install, source edits, reading code, browser-only work
against remote sites (unless a class or a project rule in `memory` covers it).
Use it or return it: a lease covers the granted commands and their resource cleanup.
No edits or repairs while holding one. When a check fails, clean up owned resources
(stop owned E2E servers), release promptly with the failure, repair without a lease,
then join the queue again at the back.

Capacity is adaptive. There is no fixed slot count. A grant is admitted when the
expected peaks of all holders plus the request fit both budgets:
  sum(held GiB) + request GiB <= total RAM - reserveGiB
  sum(held cores) + request cores <= CPU cores - reserveCpus
The member sizes its run: minutes always, GiB and cores when it knows them. A GiB
figure it leaves out takes its project's class peak: in learn mode the max of the
last 5 measured peaks (`measure-peak` writes peaks/<id>.gib and .cpus; release
records them), with the default as a floor until 3 samples exist; in fixed mode the
default. A core figure it leaves out takes the class defaultCpus that coordinators
set (0 = no core charge); measured cores only inform their vote. The coordinator
decides on the request as asked: it charges the member's figures, and acquire
refuses (exit 6) a GiB figure below the observed peak (3+ samples, learn mode) by
more than sizeMargin, unless the coordinator accepts the member's reason with
--accept-size. Example: on a 24 GiB,
10-core machine with a 6 GiB and 2-core reserve, BUILD ~10 GiB/4 cores and E2E
~8 GiB/2 cores admit one of each. A 0 figure uses none of that budget.
Swap, load and disk are a separate gate (`host-check`) that acquire runs itself.
Disk: below diskAlarmGiB free the check raises the disk alarm (a warning); below
diskFloorGiB free it blocks, and no class is granted.

Admission is by priority, then FIFO, per class across coordinators: only the first
ready entry may acquire. Every entry and task starts at priority 0; higher goes first,
and entries of one priority keep their order. A queue entry takes its task's priority
(the member its holder names) unless `wait --priority` sets its own.
An expired lease (past expiresAt) still holds its memory: its holder releases it
(puppet.py release); a coordinator needs the user's approval for a takeover.

Identity: the server knows the calling coordinator by its session: $CLAUDE_CODE_SESSION_ID
(Claude) or $CODEX_THREAD_ID (Codex; run CODEX_THREAD_ID=<thread id> coordinator.py ... when
the thread does not export it). Register once with `register C`; no command needs your own
name. Every command accepts --coordinator, --by, --from, --me, --name or --sender C when C is
the caller, and changes nothing for it; naming another coordinator is an error. Below, C is
the caller.

Before an install, MOP_TRY=1 python3 -I <skill copy>/coordinator.py <command> runs a read-only command
(pr, pr delta, release, welcome, decision|relay|waiver list, inbox, ledger, ...) in-process from that
copy; every other command goes to the server, which runs the installed helpers.

State lives in $MACHINE_LEASE_DIR (default ~/.local/state/machine-leases), not beside
this file, so every coordinator that runs any copy shares one state.

Usage: python3 -I coordinator.py <command> ...
       (the skill's other files are moplib.py, puppet.py and server.py)

Leases
  leases on|off                   machine-wide; only on the user's word
  helper list | helper remove --resource R
  helper set --resource R --session ID [--environment-id ID] [--title TITLE] [--access SCOPE] [--notes TEXT]
  role list | role remove --role master|governor
  role set --role master|governor --session ID [--environment-id ID] [--title TITLE] [--notes TEXT]
  status [--brief] | capacity
  wait CLASS --holder NAME --id ID [--minutes N] [--gib N] [--cpus N] [--commands TEXT] [--worktree P]
       [--prefer KEY=VALUE ...] [--resource NAME] [--min-free-gib N]   (pool classes)
       [--priority N] [--front]
       for an existing ID every flag is optional and only the given fields change.
       exit 2 when --minutes is over the class limit or --gib/--cpus over the whole budget: split the run.
       --priority: default the task's priority, else 0; a change moves the entry to its
       place among the others. --front: the head, at the highest priority in the queue.
       Members queue their own requests with puppet.py request; each puts a REQUEST
       message in the coordinator's inbox. Only acquire grants.
  acquire CLASS --holder NAME --id ID --worktree P --minutes N [--gib N] [--cpus N]
          [--commands TEXT] [--measure] [--accept-size]
       runs the host check itself (about 2 × swapIntervalS), then checks again under the lock.
       GiB and cores: --gib/--cpus, else the queue entry's, else the project's class peak.
       exit 0 granted, 2 --minutes over the class limit (split the run), 3 queued behind
       another entry, at a slot cap or in a settle window (another class's grant settles
       this one), 4 over the memory or core budget, 5 host BUSY or disk below the floor,
       6 undersized: a GiB figure below the observed peak by more than sizeMargin.
       --accept-size grants an undersized request: only when the member's reason fits.
       --commands records the granted scope; --measure starts measure-peak itself.
       The holder releases with puppet.py release.
  admission hold CLASS --reason TEXT | admission clear CLASS [--reason TEXT]
       no grant of CLASS while a hold is set (acquire exits 3 with its reason), for example
       while a failed run's cleanup is uncertain; status --brief and the dashboard show it
  unwait | ready CLASS --id ID    ready clears hold and review
  hold CLASS --id ID [--reason T] [--review]
       hold: the entry leaves the ready queue; the member sees HELD <reason>.
       --review: it keeps its place, but the server's auto grant skips it; only your acquire does.
  deny CLASS --id ID --reason T   remove the entry; the member sees DENIED <reason>
  up CLASS --id ID                move a ready entry ahead of the ready entry in front of it
  move CLASS --id ID --to N       move a ready entry to position N among ready entries
       up and move set the entry's priority between its new neighbours' when it is
       outside that range, so the queue stays sorted by priority
       unwait, up and move take --notify (the dashboard's queue buttons and drag): each affected
       coordinator gets an inbox message from "dashboard", delivered directly as send does
  extend CLASS --id ID --minutes N   expires N minutes from now; exit 2 when the lease would
                                  run longer than the class limit. Extension is the coordinator's
                                  decision: members ask with puppet.py extend, and the owner's
                                  inbox gets EXTEND; reply LEASE EXTENDED or ask to release
  host-check                      admission gate; exit 0 CALM, 1 BUSY (pressure or disk below
                                  the floor); prints disk=ok|alarm|blocked
  calm-wait [--settle S] [--retry S]           one CALM line when the host is calm
  measure-peak --id ID --worktree P [--interval S]   run in the background after acquire;
                                  records peak GiB (summed RSS) and peak cores (summed %CPU)
  drain-check --worktree P [--port N ...] [--process PATTERN ...]   exit 0 when nothing is left; never kills
       agent session processes (claude, codex, their direct non-shell children, the
       caller's own ancestors and process group) and bare shells do not count. puppet.py release runs the
       same check and writes result= and drained= on its event line

Config (every set and remove takes [--reason TEXT]; the event and ledger line
show who, why and each changed key with its old and new value)
  config show [--project-root P] | set-machine ... | set-project --root P ... | project-key P
       machine: --reserve-gib --reserve-cpus --size-margin --disk-floor-gib --disk-alarm-gib
                --max-swapouts --swap-interval-s --load-per-core --dashboard-port
                --max-slots CLASS=N (N=0 removes the cap)
  config set-class NAME [--description T] [--default-gib N] [--default-cpus N] [--max-minutes N]
                [--settle OTHER=S ...] [--auto-acquire on|off] [--stall-minutes N] [--reclaim-minutes N]
                [--pool-create CMD] [--pool-start CMD] [--pool-stop CMD] [--pool-delete CMD] [--pool-recycle CMD] [--pool-max N] [--pool-min N] [--pool-idle-delete-hours H] [--pool-stop-after-minutes M]
                [--pool-health CMD] [--pool-clean CMD] [--pool-find CMD] [--pool-min-free-gib N] [--pool-min-mem-gib N]
       a class with pool commands leases one named resource at a time (references/leases.md)
  resource list|add|mark|remove CLASS [--name R] [--state free|stopped|failed] [--info JSON] [--delete]
       the resources of a pool class
       stream update ... --auto-acquire on|off   same for one stream's members
       The server does pool upkeep once a minute: it stops unheld running pool resources idle past
       --pool-stop-after-minutes (release never stops), acts on a busy resource whose operation's
       process is gone (at once; 90 min with no operation record): a dead create's placeholder goes and
       CREATE-LOST names what it made; any other dead op quarantines the resource (dead-<op>), deletes unheld failed ones (not those failed as unreachable or
       after a failed delete), deletes unheld ones idle past --pool-idle-delete-hours, and
       sends the lease's coordinator POOL-EXPIRED for a lease that expired over an hour ago and
       still holds a resource.
       The server also grants the head entry of each auto class or stream (any registered
       coordinator's, with minutes and a worktree) and sends its coordinator AUTO-GRANTED, AUTO-REFUSED or
       AUTO-SKIPPED. Exit 2 and 6 refusals are left to C (split the run, or acquire --accept-size).
       An entry that waits for its own coordinator (exit 2 or 6, review, incomplete, not on auto)
       for --stall-minutes (default 20; 0 = never), or at once when its coordinator is not live, is
       stalled: it keeps its place, acquire and the auto grant pass over it, and C gets AUTO-STALLED.
       A lease expired more than --reclaim-minutes ago (default 10, pool classes 0; 0 = never) with no
       process in its worktree is released by the server as fail (AUTO-RECLAIMED to C and the member).
  config remove-class NAME        refused while the class has holders or queue entries
       project: --name --base-branch --merge-method merge|squash|rebase|auto --leases-default
                [--class CLASS --max-minutes N --minutes learn|fixed --peak learn|fixed --default-gib N
                 --default-cpus N]
       --max-minutes is the hard lease limit. release records run minutes; with --minutes learn
       config show prints suggestedMinutes, p90 of the last 10 runs + 25% (at least 5, at most
       --max-minutes), a reference that never limits a lease or sets its length.

Roster and members (coordinators write; members send messages, and request and release their own leases)
  roster | whoami [--session-id ID]   (default: this session)
  register C --focus TEXT [--pr N ...] [--general]
       claims name C for this session (tool and id from the environment). Exit 3 when another
       session holds C, unless C's handoff is open: then this session is C-new until the user
       confirms on the dashboard (a machine decision); C-new can only wait and watch.
       --general: a general-purpose coordinator with no fixed scope
  handoff      opens your name to another session's register for 2 minutes (also the dashboard's
       Hand off button, for a session that lost its id to /clear). On the user's Hand over, the new
       session is C and the old one gets HANDOFF DONE.
  heartbeat [--focus TEXT] [--pr N ...] [--status active|idle] | resign
       --status idle: no work can move. Refused (exit 3) while a member is active or
       pending, or while C holds a lease or queue entry. Paused members and their PRs stay C's as parked work. An idle
       coordinator stays live and is never reported stale; peer broadcasts and update
       votes skip it. enroll, member add|update --status active and unpark wake it.
  stream add|update --name SLUG [--label TEXT] [--goal TEXT] [--pr N ...]
       update --owner C2 hands the stream to live coordinator C2
  stream close|reopen --name SLUG | stream list [--coordinator C]
       a stream is a named goal (one or more PR stacks) that groups members on the
       dashboard. The slug is unique on the machine; only its coordinator changes it.
       add needs --label (at most 40 characters); --goal at most 140.
  stream todo add --name SLUG --text TEXT [--owner MEMBER]   (text at most 140 characters)
  stream todo set --name SLUG --id N [--text TEXT] [--status open|doing|blocked|done] [--note TEXT] [--owner MEMBER]
  stream todo list --name SLUG | stream todo show --name SLUG --id N
  stream todo req add|remove --name SLUG --id N --text REQUIREMENT
  stream todo sub add --name SLUG --id N --text TASK [--status STATUS] [--note TEXT]
  stream todo sub set --name SLUG --id N --sub-id M [--text TASK] [--status STATUS] [--note TEXT]
  stream todo verify --name SLUG --id N --status passed|failed --pr N --sha FULL_SHA --note SUMMARY
       each stream's todo list: keep it current from each UPDATE, MERGED or DONE. blocked needs --note.
  stream stale [--minutes 60]
       C's open streams: NO-MEMBERS (one line: open streams with no active member and no open todo), NO-LIST (no todos), DONE-LIST (all done: close or add the next), CHECK-IN (no todo
       progress for --minutes: send each owner a STATUS request about its open todos; recorded, so the next
       round does not repeat it), NO-ANSWER (no progress for --minutes after the check-in: tell the user).
       Each line also gives the stream members' last update, so a stale list shows apart from stale work.
       round runs it as its streams section.
  enroll --task TEXT [--by MEMBER] [--name NAME] [--pr N ...] [--stream SLUG] [--priority N] [--role scout]
       registers a task before it starts and prints the kickoff line for its prompt. Only
       coordinators start top-level sessions; --by records the member
       whose TASK REQUEST it answers. The task answers to C, not to that member
  join --text "JOIN — ..." [--local local_ID | --session LINK] [--repo owner/repo] [--project-root P] [--dry-run]
       parses a member's JOIN line (name, tool and id, worktree, task, PRs, phase, commands,
       parent, ephemeral|long-running), or a SCOUT JOIN line (name, tool and id, worktree|none, target class, targets,
       end condition, tick, parent), runs member add --status active, then prints its WELCOME. --local: the Claude
       desktop id that the dashboard links to (the JOIN carries the inner Claude Code id)
  welcome --name NAME [--project-root P]
       the WELCOME text (references/protocol.md): focus, task, PRs, pr-rules.md, the machine and
       project rules from memory, and with leases on the class lines and sizing rules
  member add|update --name NAME [--tool] [--session-id] [--worktree] [--task]
       [--pr N ...] [--repo owner/repo] [--status] [--phase] [--kind] [--latest] [--session URL]
       [--stream SLUG] [--priority N] [--parent MEMBER]   (--stream "" clears it)
       [--role puppet|scout] [--target-class CLASS] [--targets TEXT] [--tick MIN] [--end TEXT]
       [--life ephemeral|long-running] [--clear-prs (update only)]
       --life: from the JOIN. An ephemeral member LEAVEs when its task is done; a long-running one
       stays and goes idle between tasks (see idle). On an idle member, --status active, --task,
       --pr or --phase wakes it (status active)
       --role scout: a read-only watcher (references/scouts.md); it needs --target-class. Scout
       names are unique on the machine. member stale reports a scout with no tick for 2 ticks,
       or one that is paused or has an open P0, from its scouts/NAME.json
       --parent: a member that started this session outside coordinator enrollment (a record
       only; the member answers to C). On add, it takes over a pending entry of that parent
       with the same --session-id, else the same --task, else its only one
       --priority: the task's priority (default 0; higher first, below 0 for background
       work). A change also moves the task's queued lease entries and prints their ids
       updates the roster and the member's row in dashboard/<C>-state.json. Without
       --session the row links to the session from --tool and --session-id; without
       --repo, PR links use the worktree's GitHub origin (a warning when there is none)
  member remove --name NAME
  member transfer --name NAME --to C2 [--note PATH] | --cancel
  member accept --name NAME --from C1
  resign [--to C2 [--note PATH]] | adopt --from C1
       resign --to offers every member that is not done to live coordinator C2, gives C2 every stream and keeps
       C's PR claim and watch lists for it, then resigns; C2's watch prints HANDOFF; C2 runs adopt. A plain resign
       prints what it leaves without an owner. adopt --from takes what C1 offered, or, when C1 resigned without
       --to, all its members, streams, lease entries, PR claim, watch lists and decisions; it refuses a taken
       member name and prints the HANDOFF COMPLETE line to send each member.
       transfer offers a member to live coordinator C2; C2's watch prints TRANSFER; C2 runs accept.
       accept moves it in one locked write: the roster entry and its pending children,
       its queued and held lease entries (their coordinator field), its PRs and its row
  member stale [--minutes 30]   members (not done) with no update for N minutes
  park --name MEMBER [--until YYYY-MM-DD] [--notify]
  unpark --name MEMBER [--notify]
  dismiss --name TASK [--notify]
       remove the task row, its decisions and its member record. Use it for an outdated or
       incomplete task, or a done one. The dashboard's Dismiss and Archive buttons use --notify.
       park sets the member to paused; the task leaves Needs you and returns there as
       "Revisit" after --until. The dashboard's Park/Unpark buttons use --notify.
  decision add --text TEXT [--task ID] [--href URL] [--option TEXT ...] [--scope machine]
       prints the decision id. Each --option (at most 4, 60 characters each) is a
       suggested answer: the dashboard shows it as a button on the decision.
       --scope machine: one question for every coordinator (dashboard/machine-state.json);
       its answer (on the dashboard) is the user's own answer for each of
       them, and --notify tells every live coordinator
  decision answer --id ID --choice N [--notify]
       the user's answer, option N (from 1), from the dashboard's option buttons (--notify):
       clears the decision, notes it in the ledger and tells its coordinator
  decision clear (--id ID | --task TASK [--all] | --all) [--scope machine]
       --task refuses when the task has more than one decision and lists their ids; add --all
       to clear all of them. --all alone clears every decision
  decision list [--scope machine [--all]] [--json]
       id, task and text of each open decision, with its options
  note --text TEXT [--pr N]   shared ledger

Memory (the skill's own memory; coordinators write it, everyone reads it)
  memory add --text TEXT [--kind rule|note] [--project-root P] [--reason TEXT]
  memory update --id ID --text TEXT [--kind rule|note] [--project-root P] [--reason TEXT]
       replaces the text and keeps the ID
  memory list [--project-root P] [--json]      machine entries, then the project's
  memory export [--scope machine|project|all] [--project-root P]   write rules as JSON
  memory import [--file JSON] [--project-root P]   merge from file or stdin
       Project and all exports require the local project root. Give the receiving checkout
       on import of project rules. Machine scope includes the shared PR rules if present.
  memory remove --id ID [--project-root P] [--reason TEXT]
       each change logs an event (by=, reason=) and a ledger line with the old and new text
       Stored on this machine, in the state dir, never in a repository.
       Machine scope: memory/machine.json. Project scope (with --project-root):
       memory/<project-key>.json, shared by every worktree of the repository.
       Project-specific rules (for example which git hooks need a lease) live here,
       not in the skill text. Limits (GiB, slots, minutes, disk, swap, load) do not:
       they are config numbers.

Shared records (read-only; puppet.py has them too)
  inbox [--from C] [--to C] | ledger [--by C] [--pr N] | events [--id ID] [--class CLASS] [--coordinator C]
       each with [--since ISO|90s|30m|2h|1d] [--grep TEXT] [-n N (default 20, 0 all)] [--json].
       inbox --to C: messages C receives (to C or to all). events --coordinator C: C's
       grants, queue entries, lease IDs and actions. Use these, not tail, grep or jq.
  who --pr N | --worktree P | --repo owner/repo | --text TEXT
       the coordinators, members, streams, watch lists and leases that match; exit 3: no owner
  sizes --worktree P [--class CLASS]
       the project's recorded run minutes, GiB and core samples per class, the peaks
       acquire charges and the observed peaks it checks requests against
  leave --name NAME [--validated TEXT] [--no-release-check] | leave --name NAME --reject --reason TEXT
       the reply to every LEAVE, in the same turn. Accept checks the done rules: each PR of the
       member MERGED and, unless --no-release-check, carried by the latest release of its repo,
       with --validated naming the production check; then member remove, a ledger record (kind
       leave) and the reply, delivered directly where the helper can and printed with the app route for your host.
       Exit 1 when a rule fails (nothing changes): then reply with --reject
  sessions [--send]
       compares C's members with the app's live Claude sessions (claude agents --json): STALE (a
       member's session is not running; a live untracked session in its worktree is the likely new id),
       IDLE-WITH-WORK (the app shows an active member idle while it has uncommitted or unpushed work or
       an open PR: one resume message, sent with --send), NOT-CHECKED (Codex members: no listing) and
       UNTRACKED (live sessions in no roster). round runs it without --send
  idle --name NAME --wake TEXT | idle --name NAME --reject --reason TEXT
       the reply to every IDLE of a long-running member, in the same turn. Accept checks the idle
       rules: the member is long-running, each of its PRs is MERGED or CLOSED, its worktree has no
       uncommitted or unpushed commits, and it holds no lease or queue entry. Then status idle:
       not silent, not moving (C may go idle), the row "Idle" with --wake (what wakes it), a ledger
       record (kind idle) and IDLE ACCEPTED. Exit 1 when a rule fails (nothing changes): then reply
       with --reject. Wake it with member update --status active, or a new --task, --pr or --phase
  grant --id ID [--accept-size]
       acquire for a queued request, from its id: class, holder, worktree, minutes, size and
       commands come from the request. Only the request's coordinator grants it
  pr N|owner/repo#N [...] [--repo owner/repo] [--json]
       one line per PR from one GraphQL request per 10 PRs: state, full head, merge state, review,
       automerge on|off|queued(pos,state)|merged, unresolved threads, the latest review by a bot
       account (bot=login:state) and whether it is on the head, and only the required checks that do not pass. A merged PR
       shows its full merge SHA. A bare N takes --repo, else the one watched repo that has it
  release carries --pr N [...] [--tag latest|TAG] [--repo owner/repo]
       resolves the tag (latest: the latest release) to its full commit SHA and says for each
       PR whether that tag carries its full merge SHA (compare API). Exit 1 when one is not
       carried. release state --repo R [--workflow FILE] [--runs N]: the latest release and the
       newest runs of the release workflow, and whether one is still going. Both only read;
       neither dispatches a release, a deploy or a gate approval. Whether a checkpoint is still
       pending in prod is not on GitHub: check it where your release process records it
  round [--refresh-idle-worktrees] [--focus] [--pr N ...] [--status] [--stale-minutes 30] [--stream-minutes 60] [--open [--open-hours 24]] [--release-repo R [--release-workflow FILE]] [--timeout 60]
       one call per heartbeat round: heartbeat, C's leases (held, expired, queued with position,
       the head of each class), members silent for --stale-minutes, inbox lines to C since its
       last round, vote list, the pr digest of C's PRs and, with --release-repo, release state.
       Each section has its own timeout; one that hangs prints "timed out" and the round goes on
       --open shows only C's own PRs (heartbeat --pr) and those of members active or pending and
       updated within --open-hours (default 24), skips merged and closed ones and members silent
       that long, and counts what it leaves out
  pr read N [--head SHA] [--text WHAT] | pr delta N
       read records the full head SHA whose diff C read (a ledger line, kind read). delta shows
       the commits and files from C's last read head to the current head. Both commands
       are optional diff history. Record scope verification with stream todo verify.
  relay --quote "USER WORDS" [--via SESSION] [--pr N] [--about TEXT] | relay list [--pr N] [-n N]
  waiver --pr N --quote "USER WORDS" [--via SESSION] [--waives E2E] | waiver list [--pr N] [-n N]
       one ledger record type (kind relay or waiver) for the user's words that C relays, with
       the exact quote and the session that heard them. They record; they approve nothing new
  prs --path GLOB [--path ...] [--repo owner/repo]
       open PRs of members and prs-<C>.txt watch lists whose changed files match (a glob
       or a directory prefix), with their owners; --repo also covers coordinator PRs

Messaging
  send --to NAME|all --text TEXT [--file PATH] [--direct] [--no-direct]
       one command for every message from C. NAME is a coordinator, or one of C's own members or
       scouts; all is every live, awake coordinator. Every message gets an inbox record (watch shows
       it). A coordinator then gets it directly: a Claude session through its inbox socket (protocol:
       github.com/PeterSR/claude-code-socket-transport, reverse-engineered, not an Anthropic
       interface), a Codex thread through `codex queue`. For a member or scout it prints the exact
       app route to send it by (the send tool your host and its host share): a script's socket message can
       be held for the user's approval in a member session. --direct also tries the socket. A text
       over 1200 characters is refused: put the details in a file and pass --file.
  vote propose --text TEXT [--class CLASS [--project-root P] [--default-gib N] [--default-cpus N] [--max-minutes N]]
       a question every live coordinator votes on, without the user; every live peer's watch
       prints VOTE-REQUEST ID .... It passes when every live coordinator agrees, or 30 min after it was made
       with no objection (a live coordinator that has not voted agrees); one objection closes
       it. Everyone gets VOTE PASSED or VOTE ID REJECTED. --class carries lease class defaults
       from C's observations (sizes, capacity, release events; 0 = no limit) that apply when it
       passes: the machine class, or with --project-root that project's class (which wins).
       The server passes due votes once a minute.
  vote agree --id ID [--text TEXT] | vote object --id ID --text TEXT
  vote list [--all]     open votes, who has not agreed and your vote; run it each heartbeat round

Watchers and install
  watch [--interval S]
       the one Monitor source; it runs again by itself after a server restart, and it renews C's
       heartbeat once a minute while it runs. It prints
       INBOX FROM: TEXT for messages to C or to all (inbox.jsonl, never events.log), among them:
         REQUEST CLASS ID ...   C's member queued or changed an entry: check and grant it
         PRIORITY CLASS ID N by=X   another coordinator or the dashboard changed its priority
         TRANSFER NAME ...      another coordinator offers C a member: member accept
         ACCEPT NAME ...        another coordinator took a member C offered
         HANDOFF C1 to C ...    C1 resigned and handed C its stack: adopt --from C1
         EXTEND CLASS ID N min ...  C's member asks for more time (puppet.py extend): extend or refuse
         CONFIG, MEMORY, LEASES, ADMISSION   a peer changed a machine rule
         VOTE PASSED ID | VOTE ID REJECTED   the outcome of a vote
         auto: AUTO-GRANTED|AUTO-REFUSED|AUTO-SKIPPED ...   the server's auto grant
         auto: AUTO-STALLED CLASS ID ...   your entry waited too long for you; the queue now passes over it
         auto: AUTO-RECLAIMED CLASS ID ...   an expired lease with no process in its worktree was released as fail
         pool: POOL-EXPIRED ...  your lease expired over an hour ago and still holds a resource
         pool: RECYCLE-DESTROYED|RECYCLE-DESTROY-FAILED ...  a recycle failed: the resource was deleted,
               or its delete failed too and it is marked failed
       and, each 2 s:
         HEAD CLASS ID ...      an entry of C became the head (the first ready entry that is not stalled): acquire it
         VOTE-REQUEST ID by X: TEXT ...   each open vote that waits for C's vote (also those opened
                                before watch started): check your facts, then vote agree or object
         PR <ref> <state>       each of C's PRs (prs-<C>.txt, register/heartbeat --pr and C's members'
                                --pr): an open PR's state first, then each change, from the
                                server's PR poller (one conditional request per repo)
         PR-WATCHER down|up     that poller stopped (run install from the skill copy) or came back
         EXPIRED CLASS ID ...   each of C's expired leases, once, with left=N processes in its worktree
         CLOUD <task> <member> <state>   a state change of a hosted task in cloud-<C>.txt (a task
                                id or URL, member name, and optional provider per line), every --interval s
  install [--allow-rollback]    from the skill copy: copy moplib.py, coordinator.py and puppet.py into the state
       dir (replacing copies that differ), remove obsolete helpers (lease.py), record this
       copy and its commit in source.json and restart the server from it. It refuses (exit 3) a copy
       whose commit is older than the installed one (a stale checkout would roll every coordinator
       back), unless --allow-rollback. roster, whoami, register,
       heartbeat and status warn on stderr when the live copies differ from that copy

A coordinator is live while its heartbeat is newer than 40 minutes. register and
heartbeat exit 3 when a PR is owned by another live coordinator; enroll and member
exit 3 when the coordinator is not live.
"""
import argparse
import datetime as dt
import json
import re
import shlex
import shutil
import subprocess
import threading
import tempfile
from pathlib import Path
import time
import urllib.parse
import uuid
import os
import sys

# python3 -I keeps the script's own directory off sys.path; moplib is its sibling.
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.dont_write_bytecode = True  # no __pycache__ in the shared state dir
from moplib import (
    SEND_MAX, RUN, caller, captured, coordinator_prs, cenv, forward, in_run, mark, nap, restart_server, session_identity,
    DIR, CONFIG, CLOUD_PROVIDERS, cloud_adapter, MEMBER_TOOLS, SLUG, FILES, OBSOLETE, SOURCE, version_warning, PEAKS,
    INBOX, LEDGER, PRS_STATE, PRS_EVENTS, PRS_POLL_S, CLASS_NAME, read_json, write_json, load_machine, registry,
    class_names, project_key, load_project, save_project, class_peak, typical_minutes,
    suggested_minutes, over_limit, undersized, extend_lease, now, lock, unlock, log, note,
    load_roster, save_roster, live, asleep, load, save, budget, order, queue_entry,
    say, deliver, notify, automerge_state, READS, memory_path, workflow_path, add_read_commands, helper_lines, role_lines, pr_refs, gh_http, http_error,
    RULES, RULE_SCOPES, RULE_ROLES, RULE_ID_RE, rules_path, rules_project_path, rule_timestamp, parse_applies,
    load_rulebook, write_rulebook, validate_rulebook, rules_present, all_active_rules, rules_revision,
    read_cmd, run, worktree_pids, drain, pool_spec, pool_env, pool_run, pool_info, find_resource, RESOURCE_NAME, parse_prefer, prefer_matches,
    set_state, stop_resource, begin_op, end_op, op_current, op_live, BUSY_STATES, POOL_STUCK_MINUTES, delete_claimed,
    mark_failed, health_run, host_hold, host_held, failed_restart, failed_restart_end, FAIL_DELETE, CLEAN_TIMEOUT, FIND_TIMEOUT, HEALTH_MIN_FREE_GIB, HEALTH_MIN_MEM_GIB,
    SCOUT_CLASSES, scout_path, scout_state, scout_stale, scout_twins, stalled, queue_head, blocked_by, STALL_MINUTES,
    RECLAIM_MINUTES, reclaim_minutes, clean_run, record_health, clear_short, tell_member, session_or_none, detect_host, routes_to,
    adopt_thread_identity, swapouts, memory_free_pct,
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


VOTES = os.path.join(DIR, "votes.json")
VOTE_REQUEST = re.compile(r"^VOTE [0-9a-f]{8} by ")  # watch prints the request from votes.json instead
VOTED = (("default_gib", "defaultGiB"), ("default_cpus", "defaultCpus"), ("max_minutes", "maxMinutes"))
VOTE_WINDOW_MINUTES = 30  # two heartbeat rounds: a live coordinator that has not voted by then agrees


def apply_class_defaults(p):
    """Write proposal p's values into its scope: the machine class registry, or one
    project's class. Returns (before, after) for record_config."""
    if p["project"]:
        proj = load_project(p["project"])
        before = json.loads(json.dumps(proj))
        proj["classes"][p["class"]].update(p["values"])
        proj["updatedAt"] = now().isoformat()
        save_project(proj)
        return before, proj
    raw = read_json(CONFIG) or {}
    before = json.loads(json.dumps({**raw, "classes": raw.get("classes") or registry()}))
    raw.setdefault("classes", registry())[p["class"]].update(p["values"])
    raw["updatedAt"] = now().isoformat()
    write_json(CONFIG, raw)
    return before, raw


def settle_vote(v, roster):
    """Pass open vote v when every live coordinator agrees, or when VOTE_WINDOW_MINUTES have passed with no
    objection (silence agrees): apply its class defaults, if it carries some, and tell every live coordinator.
    Returns the live coordinators still waited for. The caller holds the lock."""
    waiting = [n for n, c in roster["coordinators"].items() if live(c) and not asleep(c) and v["votes"].get(n, {}).get("vote") != "agree"]
    due = now() - dt.datetime.fromisoformat(v["at"]) >= dt.timedelta(minutes=VOTE_WINDOW_MINUTES)
    if v["status"] != "open" or (waiting and not due):
        return waiting
    v["status"], v["passedAt"], v["silent"] = "passed", now().isoformat(), waiting
    how = f"vote {v['id']}" + (f", silent after {VOTE_WINDOW_MINUTES} min: {', '.join(waiting)}" if waiting else "")
    if v.get("change"):
        c = v["change"]
        before, after = apply_class_defaults(c)
        record_config(v["by"], f"{how}: {v['text']}", f"class {c['class']}" + (f" project {c['project']}" if c["project"] else ""), before, after)
    log(f"vote passed {v['id']} by={v['by']}" + (f" silent={','.join(waiting)}" if waiting else ""))
    announce(v["by"], f"VOTE PASSED {v['id']}: {v['text']}" + (f" (applied {vote_change(v)})" if v.get("change") else "")
             + (f"; silent after {VOTE_WINDOW_MINUTES} min: {', '.join(waiting)}" if waiting else ""))
    return []


def vote_change(v):
    c = v["change"]
    return f"{c['class']} ({c['project'] or 'machine'}) {json.dumps(c['values'])}"


def settle_votes():
    """Pass every open vote that is due; the server runs it once a minute. The caller holds the lock."""
    data = read_json(VOTES) or {"votes": []}
    roster = load_roster()
    open_before = [v["id"] for v in data["votes"] if v["status"] == "open"]
    for v in data["votes"]:
        settle_vote(v, roster)
    if open_before != [v["id"] for v in data["votes"] if v["status"] == "open"]:
        write_json(VOTES, data)
    return data, roster


def vote_cmd(args):
    """propose, agree, object and list: a question every live coordinator votes on, without the user. It
    passes when every live coordinator agrees, or after VOTE_WINDOW_MINUTES with no objection; one objection
    closes it. --class carries lease class defaults that apply when it passes. The caller holds the lock."""
    data, roster = settle_votes()
    if args.vcmd == "list":
        for v in data["votes"]:
            if v["status"] == "open" or args.all:
                waiting = [n for n, c in roster["coordinators"].items()
                           if live(c) and not asleep(c) and v["votes"].get(n, {}).get("vote") != "agree"]
                print(f"{v['id']} {v['status']} by {v['by']}: {v['text']}" + (f" · change {vote_change(v)}" if v.get("change") else "")
                      + (f" · waiting: {', '.join(waiting)}" if v["status"] == "open" else "")
                      + (f" · you: {v['votes'][args.by]['vote']}" if args.by in v["votes"] else ""))
        return 0
    if not live(roster["coordinators"].get(args.by)):
        print(f"{args.by} is not a live coordinator")
        return 3
    if args.vcmd == "propose":
        change = None
        values = {field: getattr(args, flag) for flag, field in VOTED if getattr(args, flag) is not None}
        if args.cls:
            if args.cls not in registry():
                print(f"unknown lease class {args.cls}; known: {', '.join(class_names())}")
                return 2
            if not values:
                print("--class needs at least one of --default-gib, --default-cpus, --max-minutes (0 = no limit)")
                return 2
            if any(x < 0 for x in values.values()):
                print("values are 0 (no limit) or more")
                return 2
            change = {"class": args.cls, "project": project_key(args.project_root)[0] if args.project_root else None, "values": values}
        elif values or args.project_root:
            print("--default-gib, --default-cpus, --max-minutes and --project-root need --class")
            return 2
        v = {"id": uuid.uuid4().hex[:8], "text": args.text, "by": args.by, "at": now().isoformat(), "status": "open",
             "votes": {args.by: {"vote": "agree", "at": now().isoformat()}}}
        if change:
            v["change"] = change
        data["votes"].append(v)
        log(f"vote propose {v['id']} by={args.by}" + (f" change={json.dumps(change, separators=(',', ':'))}" if change else ""))
        announce(args.by, f"VOTE {v['id']} by {args.by}: {args.text}" + (f" · change {vote_change(v)}" if change else "")
                 + f". Vote with vote agree --id {v['id']} or vote object --id {v['id']} --text \"<why>\". Do not ask the user. "
                 f"With no objection it passes in {VOTE_WINDOW_MINUTES} min.")
    else:
        v = next((x for x in data["votes"] if x["id"] == args.id), None)
        if not v or v["status"] != "open":
            print(f"no open vote {args.id}")
            return 3
        v["votes"][args.by] = {"vote": args.vcmd, "text": args.text or "", "at": now().isoformat()}
        log(f"vote {args.vcmd} {v['id']} by={args.by}" + (f" text={json.dumps(args.text)}" if args.text else ""))
        if args.vcmd == "object":
            v["status"] = "rejected"
            announce(args.by, f"VOTE {v['id']} REJECTED: {args.by} objects — {args.text}. Propose again with new facts.")
    waiting = settle_vote(v, roster)
    write_json(VOTES, data)
    print(f"{v['id']} {v['status']}" + (f"; waiting for {', '.join(waiting)}" if v["status"] == "open" else ""))
    return 0


def vote_upkeep():
    """In the server, once a minute: pass the votes that are due."""
    while True:
        try:
            lock()
            try:
                settle_votes()
            finally:
                unlock()
            flush_pending()
        except Exception as exc:  # keep settling; the server log shows the failure
            print(f"vote upkeep failed: {exc!r}", file=sys.stderr, flush=True)
        nap(60)


def config_cmd(args):
    machine = load_machine()
    if args.ccmd == "project-key":
        key, base = project_key(args.path)
        print(json.dumps({"key": key, "root": base}))
        return 0
    if args.ccmd == "set-machine":
        raw = read_json(CONFIG) or {}
        before = json.loads(json.dumps(raw))
        for flag, field in (("reserve_gib", "reserveGiB"), ("reserve_cpus", "reserveCpus"), ("size_margin", "sizeMargin"),
                            ("disk_floor_gib", "diskFloorGiB"), ("disk_alarm_gib", "diskAlarmGiB"),
                            ("max_swapouts", "maxSwapouts"), ("swap_interval_s", "swapIntervalS"),
                            ("load_per_core", "loadPerCore"), ("dashboard_port", "dashboardPort")):
            if getattr(args, flag) is not None:
                raw[field] = getattr(args, flag)
        merged = {**machine, **raw}
        if merged["diskAlarmGiB"] < merged["diskFloorGiB"]:
            print(f"--disk-alarm-gib ({merged['diskAlarmGiB']:g}) must be at least --disk-floor-gib ({merged['diskFloorGiB']:g})")
            return 2
        if not 0 <= merged["sizeMargin"] < 1:
            print(f"--size-margin is a fraction from 0 to below 1, got {merged['sizeMargin']:g}")
            return 2
        for item in args.max_slots or []:
            cls, _, n = item.partition("=")
            slots = raw.setdefault("maxSlots", {})
            if cls not in registry() or not n.isdigit():
                print(f"--max-slots wants CLASS=N, got {item}")
                return 2
            if int(n):
                slots[cls] = int(n)
            else:
                slots.pop(cls, None)
        raw["configured"] = True
        raw["updatedAt"] = now().isoformat()
        write_json(CONFIG, raw)
        record_config(args.by, args.reason, "machine", before, raw)
        print(json.dumps(load_machine(), indent=1))
        return 0
    if args.ccmd in ("set-class", "remove-class"):
        if not CLASS_NAME.match(args.name):
            print("class names are upper-case, for example BROWSER or TEST-DB")
            return 2
        raw = read_json(CONFIG) or {}
        before = json.loads(json.dumps({**raw, "classes": raw.get("classes") or registry()}))
        reg = raw.setdefault("classes", registry())
        if args.ccmd == "remove-class":
            state = load()
            if state.get(args.name) or state["queue"].get(args.name):
                print(f"{args.name} has holders or queue entries; release or unwait them first")
                return 3
            reg.pop(args.name, None)
            for other in reg.values():
                other.get("settle", {}).pop(args.name, None)
            raw.get("maxSlots", {}).pop(args.name, None)
        else:
            c = reg.setdefault(args.name, {"description": "", "defaultGiB": 0, "defaultCpus": 0, "maxMinutes": 0, "settle": {}})
            for flag, field in (("description", "description"), ("default_gib", "defaultGiB"), ("default_cpus", "defaultCpus"),
                                ("max_minutes", "maxMinutes"), ("stall_minutes", "stallMinutes"),
                                ("reclaim_minutes", "reclaimMinutes")):
                if getattr(args, flag) is not None:
                    c[field] = getattr(args, flag)
            if args.auto_acquire is not None:
                c["autoAcquire"] = args.auto_acquire == "on"
            for flag, field in (("pool_create", "create"), ("pool_start", "start"), ("pool_stop", "stop"),
                                ("pool_delete", "delete"), ("pool_recycle", "recycle"), ("pool_max", "max"), ("pool_min", "min"),
                                ("pool_idle_delete_hours", "idleDeleteHours"), ("pool_stop_after_minutes", "stopAfterMinutes"),
                                ("pool_health", "health"), ("pool_clean", "clean"), ("pool_find", "find"), ("pool_min_free_gib", "minFreeGiB"), ("pool_min_mem_gib", "minMemGiB")):
                value = getattr(args, flag)
                if value is not None:
                    pool = c.setdefault("pool", {})
                    if value in ("", 0):
                        pool.pop(field, None)
                    else:
                        pool[field] = value
            for item in args.settle or []:
                other, _, secs = item.partition("=")
                if not secs.isdigit():
                    print(f"--settle wants OTHER=SECONDS, got {item}")
                    return 2
                if int(secs):
                    c.setdefault("settle", {})[other] = int(secs)
                else:
                    c.setdefault("settle", {}).pop(other, None)
        raw["updatedAt"] = now().isoformat()
        write_json(CONFIG, raw)
        record_config(args.by, args.reason, f"class {args.ccmd} {args.name}", before, raw)
        print(json.dumps(reg, indent=1))
        return 0
    if args.ccmd == "set-project":
        key, base = project_key(args.root)
        proj = load_project(key, base)
        before = json.loads(json.dumps(proj))
        proj["root"] = base
        for flag, field in (("name", "name"), ("base_branch", "baseBranch"), ("merge_method", "mergeMethod"), ("leases_default", "leasesDefault")):
            if getattr(args, flag) is not None:
                proj[field] = getattr(args, flag)
        if args.pcls:
            c = proj["classes"][args.pcls]
            for flag, field in (("max_minutes", "maxMinutes"), ("minutes", "minutesMode"), ("peak", "peakMode"),
                                ("default_gib", "defaultGiB"), ("default_cpus", "defaultCpus")):
                if getattr(args, flag) is not None:
                    c[field] = getattr(args, flag)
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
        for c in class_names():
            proj["classes"][c]["peakGiB"] = class_peak(proj, c)
            proj["classes"][c]["peakCpus"] = class_peak(proj, c, "cpus")
            proj["classes"][c]["suggestedMinutes"] = suggested_minutes(proj, c)
            proj["classes"][c]["typicalMinutes"] = typical_minutes(proj, c)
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


def dismiss_cmd(args):
    """dismiss: remove a task from the dashboard: its task row, its decisions, and its member
    record when it has one. For a task the coordinator left outdated or incomplete, or one that
    is done. With --notify (the dashboard's Dismiss and Archive buttons), the coordinator gets a message."""
    lock()
    try:
        roster = load_roster()
        members = roster["members"].get(args.coordinator, [])
        m = next((x for x in members if x["name"] == args.name), None)
        path = state_path(args.coordinator)
        data = read_json(path) or {}
        t = next((x for x in data.get("tasks", []) if x.get("id") == args.name), None)
        if m is None and t is None:
            print(f"{args.name} is not a task of {args.coordinator}")
            return 3
        label = (t or {}).get("name") or (m or {}).get("task", "")
        if m is not None:
            members.remove(m)
            save_roster(roster)
        remove_task(args.coordinator, args.name)
        data = read_json(path) or {}
        data["decisions"] = [d for d in data.get("decisions", []) if d.get("task") != args.name]
        write_json(path, data)
        note(args.coordinator, f"{args.name} dismissed on the dashboard")
        log(f"dismiss {args.coordinator} {args.name}" + (" by=dashboard" if args.notify else ""))
    finally:
        unlock()
    print(f"dismissed {args.name}")
    if args.notify:
        print(notify(args.coordinator, f"The user dismissed {args.name} ({label}) on the dashboard."
                     + (" Its member is removed; tell it to stop work on it." if m is not None else "")))
    return 0


def park_cmd(args):
    """park: member status "paused", with an optional deadline (parkedUntil, a local
    date). Parked tasks stay out of Needs you; once the deadline passes the dashboard
    lists it there again as "Revisit". unpark: status "active", deadline cleared.
    With --notify (the dashboard's Park buttons), the coordinator gets a message."""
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
            message = (f"The user parked {args.name} ({m.get('task', '')})"
                       + (f" until {args.until}" if args.until else " with no deadline")
                       + " on the dashboard. Tell its member to stop work on it until it is unparked.")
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
            message = f"The user unparked {args.name} ({m.get('task', '')}) on the dashboard. Tell its member to resume."
        m["updatedAt"] = now().isoformat()
        save_roster(roster)
        log(f"{args.cmd} {args.coordinator} {args.name}" + (f" until={args.until}" if args.cmd == "park" and args.until else "")
            + (" by=dashboard" if args.notify else ""))
    finally:
        unlock()
    print(done)
    if args.notify:
        print(notify(args.coordinator, message))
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
    is open (`handoff`, or the dashboard): then this session is C-new until the user confirms on the dashboard."""
    coords, name = roster["coordinators"], args.name
    sid, tool = session_identity()
    if not SLUG.match(name) or name == MACHINE or name.endswith("-new"):
        print(f"the name must be a lowercase slug other than {MACHINE} and not end in -new, for example claude-scope-ux")
        return 2
    mine = next((n for n, c in coords.items() if c.get("sessionId") == sid), None)
    if mine and mine != name:
        print(f"this session is coordinator {mine}; resign it first")
        return 3
    clash = pr_conflicts(roster, name, args.pr or [])
    if clash:
        print(json.dumps({"owned_by_other": clash}))
        return 3
    if cur and cur.get("sessionId") != sid:
        h = cur.get("handoff") or {}
        if not h or h.get("to") or dt.datetime.fromisoformat(h["until"]) < now():
            print(json.dumps({"name_in_use": {name: {k: cur.get(k) for k in ("tool", "focus", "heartbeat", "status")}},
                              "hint": f"{name}'s session runs coordinator.py handoff, or the user opens a handoff on the dashboard; "
                                      f"then register within {HANDOFF_SECONDS // 60} minutes"}))
            return 3
        h["to"] = {"sessionId": sid, "tool": tool, "focus": args.focus, "prs": args.pr or [], "general": args.general,
                   "at": now().isoformat()}
        item = add_decision(name, f"Hand coordinator {name} to the new {tool} session {sid}? Until you confirm, it is {name}-new.",
                            ["Hand over", "Keep the current session"], MACHINE, extra={"handoff": name})
        h["decision"] = item["id"]
        save_roster(roster)
        log(f"handoff register {name}-new tool={tool}")
        note(name, f"{name}-new ({tool} {sid}) registered for the handoff; machine decision {item['id']} asks the user")
        print(json.dumps({"pending": f"{name}-new", "decision": item["id"],
                          "next": "you act as " + f"{name}-new until the user confirms on the dashboard; coordinator.py watch shows the answer"}))
        return 0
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
    print(json.dumps({"coordinator": coords[name], "leases": roster["leases"]}, indent=1))
    return 0


def record_handoff_answer(name, yes):
    """The user's answer to a handoff's machine decision. The caller holds the lock."""
    roster = load_roster()
    cur = roster["coordinators"].get(name)
    to = ((cur or {}).get("handoff") or {}).get("to")
    if not to:
        return
    old_tool, old_sid = cur.get("tool"), cur.get("sessionId")
    cur.pop("handoff")
    if yes:
        cur.update({"tool": to["tool"], "sessionId": to["sessionId"], "focus": to["focus"] or cur.get("focus"),
                    "general": to["general"], "heartbeat": now().isoformat(), "status": "active"})
        cur.pop("sleptAt", None)
        if to["prs"]:
            cur["prs"] = to["prs"]
    save_roster(roster)
    log(f"handoff {'confirmed' if yes else 'rejected'} {name}")
    note(name, f"handoff to {to['tool']} {to['sessionId']} {'confirmed' if yes else 'rejected'} by the user")
    if yes:
        say("dashboard", f"HANDOFF CONFIRMED: this session is now coordinator {name}. Run coordinator.py watch again.", f"{name}-new")
        print(deliver(name, to["tool"], to["sessionId"], f"HANDOFF CONFIRMED: this session is now coordinator {name}. Run coordinator.py watch again."))
        print(deliver(name, old_tool, old_sid, f"HANDOFF DONE: this session is no longer coordinator {name}. Stop your watchers and heartbeat."))
    else:
        say("dashboard", f"HANDOFF REJECTED: the user kept {name} with its current session.", f"{name}-new")
        print(deliver(name, to["tool"], to["sessionId"], f"HANDOFF REJECTED: the user kept {name} with its current session."))


def roster_cmd(args):
    roster = load_roster()
    coords = roster["coordinators"]
    if args.cmd == "leases":
        roster["leases"] = args.mode
        save_roster(roster)
        log(f"leases {args.mode} by={args.by}")
        note(args.by, f"leases {args.mode}")
        announce(args.by, f"LEASES {args.mode} by {args.by}")
        return 0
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
                  f"coordinator.py register {args.name} before then, and the user confirms it on the dashboard")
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
                lstate = load()
                leased = [f"{c} {h['id']}" for c in class_names() for h in lstate[c] if h.get("coordinator") == args.name]
                queued = [f"{c} {q['id']}" for c in class_names() for q in lstate["queue"][c] if q.get("coordinator") == args.name]
                if leased or queued:
                    print(json.dumps({"not_idle": {"leases": leased, "queue": queued}}))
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
        upsert_task(args.coordinator, name, {"name": args.task, "phase": "Enrolled, not started", "kind": "work", "stream": stream or ""})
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
        remove_task(args.coordinator, args.name)
        if m and m.get("role") == "scout":
            try:
                os.remove(scout_path(args.name))
            except OSError:
                pass
        note(args.coordinator, f"{args.name} left")
        return 0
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
                remove_task(args.coordinator, m["name"])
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
    moved = None
    if args.priority is not None and args.priority != m.get("priority", 0):
        m["priority"] = args.priority
        moved = reprioritize(args.coordinator, args.name, args.priority)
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
    m["updatedAt"] = now().isoformat()
    save_roster(roster)
    row = {}
    for flag, field in (("task", "name"), ("phase", "phase"), ("kind", "kind"), ("latest", "latest"), ("worktree", "worktree"), ("session", "session"),
                        ("stream", "stream")):
        if getattr(args, flag, None) is not None:
            row[field] = getattr(args, flag)
    identity = (m.get("tool"), m.get("sessionId"))
    if args.session is None and (args.mcmd == "add" or identity != previous_identity):
        row["session"] = session_link(*identity, host=m.get("host")) or ""
    if (member_prs is not None or args.repo) and m.get("repo"):
        row["links"] = [{"label": f"PR #{n}", "href": f"https://github.com/{m['repo']}/pull/{n}"} for n in m.get("prs", [])]
    if args.mcmd == "add":
        row.setdefault("phase", "Watching" if role == "scout" else "Joined")
    upsert_task(args.coordinator, args.name, row,
                keep_session=args.session is None and identity == previous_identity)
    if args.mcmd == "add" and role == "scout":
        note(args.coordinator, f"scout {args.name} joined: {m.get('targetClass')} {m.get('targets', '')} "
                               f"(tick {m.get('tickMin', 15)} min, until {m.get('end') or 'long-running'})")
    elif args.mcmd == "add":
        by = f", child of {m['parent']}" if m.get("parent") and m["parent"] != args.coordinator else ""
        note(args.coordinator, f"{args.name} joined{by}: {m.get('task', '')} (PRs {' '.join('#' + str(n) for n in m.get('prs', [])) or 'none'})")
    if moved:
        print(json.dumps({"moved": moved}))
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
    names, prs, leases = move_members(roster, src, dst, moving)
    log(f"accept {args.name} from={src} to={dst} by={dst}" + (f" leases={','.join(leases)}" if leases else ""))
    note(dst, f"took {', '.join(names)} from {src}" + (f"; PRs {' '.join('#' + str(n) for n in prs)}" if prs else "")
         + (f"; leases {', '.join(leases)}" if leases else ""))
    say(dst, f"ACCEPT {', '.join(names)}: {dst} took custody" + (f"; PRs {' '.join('#' + str(n) for n in prs)}" if prs else "")
        + (f"; leases {', '.join(leases)}" if leases else "") + ". Stop directing it.", src)
    print(json.dumps({"moved": names, "prs": prs, "leases": leases}))
    return 0


def move_members(roster, src, dst, moving, all_leases=False):
    """Move the member records in moving from src to dst in one write: the roster entries, their PRs (out of
    src's claim, into dst's), their queued and held lease entries (with all_leases, every entry that names
    src, for a src that is gone), and their dashboard rows and decisions. The caller holds the lock and has
    checked that no name is taken under dst. Returns (names, prs, lease ids)."""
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
    state, machine = load(), load_machine()
    leases = []
    for c in class_names(machine):
        for q in state[c] + state["queue"][c]:
            if q["coordinator"] == src and (all_leases or q["holder"].partition(" ")[0] in names):
                q["coordinator"] = dst
                leases.append(q["id"])
    if leases:
        save(state, machine)
    old = read_json(state_path(src)) or {}
    rows = {t["id"]: t for t in old.get("tasks", [])}
    for n in names:
        remove_task(src, n)
        upsert_task(dst, n, {k: v for k, v in rows.get(n, {"name": next(x.get("task") for x in moving if x["name"] == n)}).items() if k != "id"})
    moved = [d for d in (read_json(state_path(src)) or {}).get("decisions", []) if d.get("task") in names]
    if moved:
        data = read_json(state_path(src)) or {}
        data["decisions"] = [d for d in data.get("decisions", []) if d not in moved]
        write_json(state_path(src), data)
        data = read_json(state_path(dst)) or {}
        data.setdefault("decisions", []).extend(moved)
        write_json(state_path(dst), data)
    return names, prs, leases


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
    names, member_prs, leases = move_members(roster, src, me, moving, all_leases=gone)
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
        left = (read_json(state_path(src)) or {}).get("decisions", [])
        if left:
            data = read_json(state_path(me)) or {}
            data.setdefault("decisions", []).extend(left)
            write_json(state_path(me), data)
            data = read_json(state_path(src)) or {}
            data["decisions"] = []
            write_json(state_path(src), data)
    all_prs = list(dict.fromkeys(prs + member_prs))
    log(f"adopt from={src} to={me} members={','.join(names) or '-'} streams={','.join(streams) or '-'}"
        + (f" leases={','.join(leases)}" if leases else ""))
    note(me, f"adopted from {src}: members {', '.join(names) or 'none'}; streams {', '.join(streams) or 'none'}; PRs "
         + (" ".join("#" + str(n) for n in all_prs) or "none"))
    print(json.dumps({"adopted": names, "streams": streams, "prs": all_prs, "leases": leases, "prs_owned_by_other": skipped}))
    for m in moving:
        if m.get("tool") in CLOUD_PROVIDERS or m.get("status") == "pending" or not m.get("sessionId"):
            print(f"{m['name']}: no session to tell ({m.get('tool')}, {m.get('status')}); it is yours now")
            continue
        line = f"HANDOFF COMPLETE — {m['name']} — {'SCOUT JOIN' if m.get('role') == 'scout' else 'JOIN'} {me}"
        say(me, line, m["name"])
        print(f"send to {m['name']} by its app route ({native_route(m)}): {line}")
    return 0


def reprioritize(coord, name, priority):
    """Give the task's queued lease entries its new priority and re-order each queue.
    Returns {CLASS: [ids]} of the moved entries, so the coordinator can tell their new turn."""
    state, machine = load(), load_machine()
    moved = {}
    for c in class_names(machine):
        for q in state["queue"][c]:
            if q["coordinator"] == coord and q["holder"].partition(" ")[0] == name and q.get("priority", 0) != priority:
                q["priority"] = priority
                moved.setdefault(c, []).append(q["id"])
                log(f"priority {c} {q['id']} {priority} by={coord}")
        order(state["queue"][c])
    if moved:
        save(state, machine)
    return moved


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
        if args.auto_acquire is not None:
            cur["autoAcquire"] = args.auto_acquire == "on"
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


def state_path(coord):
    return os.path.join(DIR, "dashboard", f"{coord}-state.json")


def needs_host_link(tool, session_id, host=None):
    return (host == "t3-code" or tool in ("antigravity", "t3")
            or (session_id or "").startswith(("mcp:", "thread:mcp:")))


def session_link(tool, session_id, host=None):
    """Deep link for the dashboard, from the tool and its session or thread id."""
    if not session_id:
        return None
    if tool in CLOUD_PROVIDERS:
        return cloud_adapter(tool).session_link(session_id)
    if needs_host_link(tool, session_id, host):
        return None
    if tool == "claude":
        return f"claude://claude.ai/epitaxy/{session_id}"
    if tool == "codex":
        return f"codex://threads/{session_id}"
    return None


def github_repo(worktree):
    """owner/repo of the worktree's GitHub origin remote, or None."""
    out = subprocess.run(["git", "-C", os.path.expanduser(worktree), "remote", "get-url", "origin"],
                         capture_output=True, text=True, stdin=subprocess.DEVNULL)
    hit = re.search(r"github\.com[:/]([^/\s]+/[^/\s]+?)(?:\.git)?/?$", out.stdout.strip()) if out.returncode == 0 else None
    return hit.group(1) if hit else None


def upsert_task(coord, task_id, fields, *, keep_session=False):
    """Create or update the dashboard row for a member in dashboard/<coord>-state.json."""
    path = state_path(coord)
    data = read_json(path) or {}
    tasks = data.setdefault("tasks", [])
    row = next((t for t in tasks if t.get("id") == task_id), None)
    if row is None:
        row = {"id": task_id}
        tasks.append(row)
    if keep_session and row.get("session"):
        fields.pop("session", None)
    row.update({k: v for k, v in fields.items() if v is not None})
    data["updated"] = now().strftime("%H:%MZ")
    write_json(path, data)


def remove_task(coord, task_id):
    path = state_path(coord)
    data = read_json(path) or {}
    data["tasks"] = [t for t in data.get("tasks", []) if t.get("id") != task_id]
    data["updated"] = now().strftime("%H:%MZ")
    write_json(path, data)


MAX_OPTIONS = 4
MAX_OPTION_CHARS = 60


MACHINE = "machine"  # the dashboard source of machine-scope decisions; no coordinator has this name


def add_decision(by, text, options, scope=None, task=None, href=None, extra=None):
    """Append a decision to dashboard/<by>-state.json, or with scope machine to
    dashboard/machine-state.json (one question for every coordinator). The caller holds the lock."""
    path = state_path(MACHINE if scope == MACHINE else by)
    data = read_json(path) or {}
    item = {"id": uuid.uuid4().hex[:8], "text": text}
    if scope == MACHINE:
        item["by"] = by
    if task:
        item["task"] = task
    if href:
        item["href"] = href
    if options:
        item["options"] = options
    item.update(extra or {})
    data.setdefault("decisions", []).append(item)
    data["updated"] = now().strftime("%H:%MZ")
    write_json(path, data)
    return item


def decision_cmd(args):
    """add, answer and clear. answer is the user's choice from the dashboard; it runs in
    another process than the owner's, so it takes the lock. A machine-scope decision
    (--scope machine; the dashboard answers it as machine) is one question for every coordinator:
    the answer is the user's own answer for each of them, and each live one is told."""
    if args.dcmd == "add" and args.option:
        if len(args.option) > MAX_OPTIONS or any(len(o) > MAX_OPTION_CHARS or not o.strip() for o in args.option):
            print(f"at most {MAX_OPTIONS} options, each 1 to {MAX_OPTION_CHARS} characters")
            return 2
    if args.dcmd == "clear" and not (args.id or args.task or args.all):
        print("decision clear needs --id ID, --task TASK or --all")
        return 2
    scope = getattr(args, "scope", None)
    machine_scope = scope == MACHINE or args.by == MACHINE
    path = state_path(MACHINE if machine_scope else args.by)
    if args.dcmd == "list":
        items = [d for d in (read_json(path) or {}).get("decisions") or []
                 if not (machine_scope and isinstance(d, dict) and d.get("by") != args.by) or args.all]
        if args.json:
            print(json.dumps(items, indent=1))
            return 0
        for d in items:
            if not isinstance(d, dict):
                print(f"(legacy) {d}")
                continue
            opts = " | ".join(f"{i}. {o}" for i, o in enumerate(d.get("options") or [], 1))
            print(f"{d['id']} task={d.get('task') or '-'}{' by=' + d['by'] if d.get('by') else ''}: {d.get('text', '')}"
                  + (f"  [{opts}]" if opts else ""))
        print(f"{len(items)} decisions for {MACHINE if machine_scope else args.by}")
        return 0
    lock()
    try:
        if args.dcmd == "add":
            item = add_decision(args.by, args.text, args.option, scope, args.task, args.href)
            data = read_json(path)
            log(f"decision add {item['id']} scope={scope or 'coordinator'} by={args.by}")
            print(f"decision {item['id']} added · {len(data['decisions'])} decisions for {MACHINE if machine_scope else args.by}")
            return 0
        data = read_json(path) or {}
        items = data.setdefault("decisions", [])
        if args.dcmd == "answer":
            item = next((d for d in items if isinstance(d, dict) and d.get("id") == args.id), None)
            options = (item or {}).get("options") or []
            if item is None or not 1 <= args.choice <= len(options):
                print(f"decision {args.id} of {args.by} has changed or is answered; reload the dashboard")
                return 3
            answer = options[args.choice - 1]
            if item.get("handoff"):
                record_handoff_answer(item["handoff"], args.choice == 1)
            data["decisions"] = [d for d in items if d is not item]
            task = item.get("task", "")
            done = f"Answered{' for ' + task if task else ''}: {answer}"
            whom = " for every coordinator" if machine_scope else ""
            message = (f"The user answered the decision{' for ' + task if task else ''}{whom} on the dashboard: \"{answer}\" "
                       f"(question: \"{item.get('text', '')}\"). This is the user's answer; act on it.")
        else:
            def mine(d):
                """Machine scope clears only your own items. A legacy string decision has no
                id, task or author: only a coordinator-scope --all without --task clears it."""
                if not isinstance(d, dict):
                    return not machine_scope and args.all and not args.task and not args.id
                if machine_scope and d.get("by") != args.by:
                    return False
                if args.id:
                    return d.get("id") == args.id
                return not args.task or d.get("task") == args.task
            hit = [d for d in items if mine(d)]
            if args.id and not hit:
                print(f"no decision {args.id} for {MACHINE if machine_scope else args.by}; see decision list")
                return 3
            if args.task and not args.all and len(hit) > 1:
                print(f"{len(hit)} decisions have task {args.task!r}; clear one with --id, or all of them with "
                      f"--task {args.task!r} --all:")
                for d in hit:
                    print(f"  {d['id']}: {d.get('text', '')[:100]}")
                return 2
            data["decisions"] = [d for d in items if d not in hit]
            done = f"cleared {len(hit)}"
        data["updated"] = now().strftime("%H:%MZ")
        write_json(path, data)
        if args.dcmd == "answer":
            log(f"decision answer {args.by} {args.id} choice={args.choice}" + (" by=dashboard" if args.notify else ""))
            note("dashboard" if args.notify else args.by, f"User decision{' for ' + task if task else ''}{whom}: {answer} ({item.get('text', '')})")
    finally:
        unlock()
    print(f"{done} · {len(data['decisions'])} decisions for {MACHINE if machine_scope else args.by}")
    if args.dcmd == "answer" and args.notify:
        targets = [n for n, c in load_roster()["coordinators"].items() if live(c)] if machine_scope else [args.by]
        for name in targets:
            print(notify(name, message))
    return 0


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


def rule_time(value):
    """Compare instants, including offsets from peers in different time zones."""
    if not isinstance(value, str):
        raise ValueError("missing rule timestamp")
    stamp = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    if stamp.utcoffset() is None:
        raise ValueError("rule timestamp needs a time zone")
    return stamp


def memory_store(path):
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        return {"entries": []}
    if not isinstance(data, dict) or not isinstance(data.get("entries"), list):
        raise ValueError("invalid local memory file")
    return data


def shared_pr_rules(path):
    try:
        with path.open(encoding="utf-8", newline="") as f:
            text = f.read()
            micros = os.fstat(f.fileno()).st_mtime_ns // 1000
    except FileNotFoundError:
        return None
    stamp = dt.datetime(1970, 1, 1, tzinfo=dt.timezone.utc) + dt.timedelta(microseconds=micros)
    return {"id": "pr-rules.md", "updatedAt": stamp.isoformat(), "text": text}


def export_rules(args, pr_path):
    scope = args.scope or ("project" if args.project_root else "machine")
    if scope in ("project", "all") and not args.project_root:
        raise ValueError("project rules need --project-root")
    payload = {"version": 1}
    for name in (("machine", "project") if scope == "all" else (scope,)):
        path, _ = memory_path(args.project_root if name == "project" else None)
        payload[name] = [dict(e, updatedAt=e.get("updatedAt") or e["at"])
                         for e in memory_store(path)["entries"] if e["kind"] == "rule"]
    if "machine" in payload:
        pr = shared_pr_rules(pr_path)
        if pr is not None:
            payload["prRules"] = pr
    print(json.dumps(payload, indent=2))
    return 0


def merge_rules(data, incoming):
    if not isinstance(incoming, list):
        raise ValueError("rules must be an array")
    entries = data["entries"]
    indices = {e["id"]: i for i, e in enumerate(entries)}
    seen = set()
    changed = 0
    for rule in incoming:
        if not isinstance(rule, dict) or rule.get("kind") != "rule":
            raise ValueError("expected a memory rule")
        if not all(isinstance(rule.get(k), str) for k in ("id", "text", "at", "by")):
            raise ValueError("missing or invalid memory rule fields")
        rule_id = rule["id"]
        if not re.fullmatch(r"m-[0-9a-f]{1,32}", rule_id) or rule_id in seen:
            raise ValueError("invalid or duplicate rule id")
        seen.add(rule_id)
        rule_time(rule["at"])
        incoming_time = rule_time(rule.get("updatedAt"))
        if rule_id in indices:
            index = indices[rule_id]
            local = entries[index]
            if incoming_time <= rule_time(local.get("updatedAt") or local["at"]):
                continue
            entries[index] = rule
        else:
            entries.append(rule)
        changed += 1
    return changed


def import_rules(args, payload, pr_path):
    if (not isinstance(payload, dict) or type(payload.get("version")) is not int or payload["version"] != 1
            or not {"machine", "project"}.intersection(payload)
            or set(payload) - {"version", "machine", "project", "prRules"}):
        raise ValueError("expected a version 1 rules export")
    if "project" in payload and not args.project_root:
        raise ValueError("supply --project-root for the receiving checkout")
    writes = {}
    changed = 0
    for scope in ("machine", "project"):
        if scope in payload:
            path, _ = memory_path(args.project_root if scope == "project" else None)
            data = memory_store(path)
            count = merge_rules(data, payload[scope])
            if count:
                writes[path] = data
                changed += count

    # Validate all scopes before publishing any of them. A retry skips completed writes.
    pr = payload.get("prRules")
    replace_pr = False
    if "prRules" in payload:
        if ("machine" not in payload or not isinstance(pr, dict) or pr.get("id") != "pr-rules.md"
                or not isinstance(pr.get("text"), str)):
            raise ValueError("invalid machine PR rules document")
        stamp = rule_time(pr.get("updatedAt"))
        local = shared_pr_rules(pr_path)
        replace_pr = local is None or stamp > rule_time(local["updatedAt"])
    if replace_pr:
        epoch = dt.datetime(1970, 1, 1, tzinfo=dt.timezone.utc)
        nanos = ((stamp - epoch) // dt.timedelta(microseconds=1)) * 1000
        with tempfile.NamedTemporaryFile(dir=pr_path.parent, delete=False) as f:
            tmp = Path(f.name)
        try:
            tmp.write_bytes(pr["text"].encode("utf-8"))
            os.utime(tmp, ns=(nanos, nanos))
            os.replace(tmp, pr_path)
        finally:
            tmp.unlink(missing_ok=True)
    for path, data in writes.items():
        write_json(path, data)
    if changed or replace_pr:
        note(args.by, f"Imported {changed} memory rules; shared PR rules updated: {replace_pr}")
    print(f"Imported {changed} memory rules. Shared PR rules updated: {replace_pr}.")
    return 0


def sync_rules(args):
    try:
        if args.mcmd == "import":
            if args.file:
                with open(args.file, encoding="utf-8") as f:
                    payload = json.load(f)
            else:
                payload = json.load(sys.stdin)
        pr_path = Path(DIR) / "pr-rules.md"
        lock()
        try:
            if args.mcmd == "export":
                return export_rules(args, pr_path)
            return import_rules(args, payload, pr_path)
        finally:
            unlock()
    except (OSError, ValueError, OverflowError) as exc:
        print(f"memory {args.mcmd}: {exc}", file=sys.stderr)
        return 2


def memory_cmd(args):
    """add, update (same ID) and remove. Each change logs one event and one ledger line
    with who and why, and messages every live peer coordinator."""
    path, name = memory_path(args.project_root)
    lock()
    try:
        data = read_json(path) or {"entries": []}
        if args.mcmd == "add":
            entry = {"id": f"m-{uuid.uuid4().hex}", "kind": args.kind, "text": args.text,
                     "by": args.by, "at": dt.datetime.now(dt.timezone.utc).isoformat()}
            data["entries"].append(entry)
            write_json(path, data)
            log(f"memory add {name} {entry['id']} by={args.by}{reason_field(args.reason)}")
            note(args.by, f"memory {name} {entry['id']} added: {args.text}" + (f" (reason: {args.reason})" if args.reason else ""))
            announce(args.by, f"MEMORY {name} {entry['id']} added by {args.by}: {args.text}" + (f" (reason: {args.reason})" if args.reason else ""), members=True)
            print(entry["id"])
            return 0
        entry = next((x for x in data["entries"] if x["id"] == args.id), None)
        if entry is None:
            print(f"no memory entry {args.id} in {name}")
            return 3
        if args.mcmd == "update":
            old = entry["text"]
            entry["text"] = args.text
            if args.kind:
                entry["kind"] = args.kind
            entry.update({"updatedBy": args.by, "updatedAt": dt.datetime.now(dt.timezone.utc).isoformat()})
            change = f"changed from {json.dumps(old)} to {json.dumps(args.text)}"
        else:
            data["entries"].remove(entry)
            change = f"removed: {json.dumps(entry['text'])}"
        write_json(path, data)
        log(f"memory {args.mcmd} {name} {args.id} by={args.by}{reason_field(args.reason)}")
        note(args.by, f"memory {name} {args.id} {change}" + (f" (reason: {args.reason})" if args.reason else ""))
        announce(args.by, f"MEMORY {name} {args.id} {change} by {args.by}" + (f" (reason: {args.reason})" if args.reason else ""), members=True)
        return 0
    finally:
        unlock()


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


def rules_migrate_cmd(args):
    """Convert legacy memory/*.json files into categorized Markdown rulebooks, backing up .json to .json.bak."""
    try:
        lock()
        try:
            jobs = [(memory_path(), getattr(args, "default_scope", "machine"))]
            if args.project_root:
                jobs.append((memory_path(args.project_root), "project"))
            migrated = 0
            for (jpath, jname), target_scope in jobs:
                if not os.path.exists(jpath):
                    continue
                entries = (read_json(jpath) or {}).get("entries") or []
                p_act, key = rules_path(target_scope, args.project_root if target_scope == "project" else None)
                existing = load_rulebook(p_act)
                seen = {r["id"] for r in existing}
                added = 0
                for e in entries:
                    rid = e.get("id") or f"r-{uuid.uuid4().hex[:8]}"
                    if rid in seen:
                        continue
                    text = (e.get("text") or "").strip()
                    if not text:
                        continue
                    first = text.splitlines()[0].strip()
                    title = (first[:77] + "...") if len(first) > 80 else first
                    existing.append({
                        "id": rid,
                        "title": title,
                        "category": "Migrated",
                        "status": "active",
                        "applies": ["all"],
                        "updated": e.get("updatedAt") or e.get("at") or dt.datetime.now(dt.timezone.utc).isoformat(),
                        "by": e.get("updatedBy") or e.get("by") or "coordinator",
                        "body": text,
                    })
                    seen.add(rid)
                    added += 1
                if not args.dry_run:
                    write_rulebook(p_act, rulebook_title(target_scope, key), existing)
                    if not getattr(args, "keep_json", False):
                        os.replace(jpath, jpath + ".bak")
                migrated += added
                print(f"{'would migrate' if args.dry_run else 'migrated'} {added} entries from {jname}.json -> {p_act}")
            rev = rules_revision(args.project_root) if not args.dry_run else "dry-run"
            if migrated and not args.dry_run:
                note(args.by, f"Migrated {migrated} legacy JSON memory entries to Markdown rulebooks (rules-rev {rev})")
                log(f"rules migrate count={migrated} rev={rev} by={args.by}")
            print(f"Done ({migrated} entries; rules-rev {rev}).")
            return 0
        finally:
            unlock()
    except (OSError, ValueError) as exc:
        print(f"rules migrate: {exc}", file=sys.stderr)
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


# ---------------------------------------------------------------- leases


def brief(state):
    """One line per holder and per class queue, then the budget."""
    t = now()
    lines = []
    for c in class_names():
        for h in state[c]:
            left = int((dt.datetime.fromisoformat(h["expiresAt"]) - t).total_seconds() // 60)
            status = f"EXPIRED {-left} min ago" if left < 0 else f"{left} min left"
            lines.append(f"{c} held  {h['id']} ({h['coordinator']}, {h['gib']} GiB, {h['cpus']} cores) {status} — {h['holder'][:60]}")
            if h.get("commands"):
                lines.append(f"           covers: {h['commands'][:120]}")
        q = state["queue"][c]
        ready = [x for x in q if not x.get("hold")]
        first = queue_head(q)
        prio = f", priority {first['priority']}" if first and first.get("priority") else ""
        head = f"head {first['id']} ({first['coordinator']}{prio})" if first else "no ready entry"
        stalls = [x for x in ready if stalled(x)]
        lines.append(f"{c} queue {len(ready)} ready, {len(q) - len(ready)} on hold — {head}"
                     + "".join(f"; STALLED {x['id']} ({x['coordinator']}): {x['stall']['reason']}" for x in stalls))
    for c, hold in state.get("admission", {}).items():
        lines.append(f"{c} ADMISSION HOLD by {hold['by']} since {hold['at'][11:16]}Z — {hold['reason']}")
    b = state["budget"]
    lines.append(f"budget {b['freeGiB']} of {b['limitGiB']} GiB free · {b['freeCpus']} of {b['limitCpus']} cores free"
                 f" · capacity {b['capacity']} · peaks {b['peakGiB']} GiB {b['peakCpus']} cores")
    return "\n".join(lines)


def queue_edit_cmd(args):
    """unwait, up and move. With --notify, tell each affected coordinator after the lock is released."""
    lock()
    try:
        state, machine = load(), load_machine()
        queue = state["queue"][args.cls]
        i = next((n for n, q in enumerate(queue) if q["id"] == args.id), None)
        if i is None:
            print(f"{args.id} is not queued for {args.cls}")
            return 0 if args.cmd == "unwait" else 3
        entry = queue[i]
        if args.cmd == "unwait":
            del queue[i]
            done = f"removed {args.id} from the {args.cls} queue"
            message = (f"The user cancelled {args.cls} queue entry {args.id} ({entry['holder']}) on the dashboard. "
                       "Tell its member; queue it again only if the user agrees.")
            to = [entry["coordinator"]]
            log(f"unwait {args.cls} {args.id}" + (" by=dashboard" if args.notify else ""))
        else:
            if entry.get("hold"):
                print(f"{args.id} is on hold; mark it ready first")
                return 3
            ready = [n for n, q in enumerate(queue) if not q.get("hold")]
            pos = ready.index(i) + 1
            target = max(1, min(pos - 1 if args.cmd == "up" else args.to, len(ready)))
            if target == pos:
                print(f"{args.id} is already at {args.cls} position {pos} among ready entries")
                return 0
            other = queue[ready[target - 1]]
            queue.pop(i)
            j = queue.index(other) + (target > pos)
            queue.insert(j, entry)
            # Keep the queue sorted by priority, so a later sort keeps the new place:
            # the entry takes a priority between its neighbours'.
            old = entry.get("priority", 0)
            new = old
            if j + 1 < len(queue):
                new = max(new, queue[j + 1].get("priority", 0))
            if j:
                new = min(new, queue[j - 1].get("priority", 0))
            if new != old:
                entry["priority"] = new
            prio = f" at priority {new}" if new != old else ""
            side = "ahead of" if target < pos else "behind"
            done = f"moved {args.id} to {args.cls} position {target}{prio}, {side} {other['id']}"
            message = (f"The user moved {args.cls} queue entry {args.id} ({entry['holder']}) from position {pos} to {target}{prio}, "
                       f"{side} {other['id']} ({other['holder']}), on the dashboard. Tell the affected members their new turn.")
            to = list(dict.fromkeys([entry["coordinator"], other["coordinator"]]))
            log(f"{args.cmd} {args.cls} {args.id} to {target} {side} {other['id']}" + (" by=dashboard" if args.notify else ""))
        save(state, machine)
    finally:
        unlock()
    print(done)
    for name in to if args.notify else []:
        print(notify(name, message))
    return 0


def admission_cmd(args, state, machine):
    """hold: no grant of CLASS until clear, for example while a failed run's cleanup is
    uncertain or the disk is low. acquire refuses with exit 3 and the hold's reason.
    The caller holds the lock."""
    holds = state.setdefault("admission", {})
    if args.acmd == "hold":
        holds[args.cls] = {"by": args.by, "reason": args.reason, "at": now().isoformat()}
        verb = "hold"
    elif args.cls not in holds:
        print(f"no admission hold on {args.cls}")
        return 0
    else:
        old = holds.pop(args.cls)
        verb = "clear"
        if old["by"] != args.by:
            print(f"cleared the hold of {old['by']}: {old['reason']}")
    save(state, machine)
    log(f"admission {verb} {args.cls} by={args.by}" + (f" reason={json.dumps(args.reason)}" if args.reason else ""))
    note(args.by, f"admission {verb} {args.cls}" + (f": {args.reason}" if args.reason else ""))
    announce(args.by, f"ADMISSION {verb} {args.cls} by {args.by}" + (f": {args.reason}" if args.reason else ""))
    return 0


def acquire_checks(args, state, machine):
    """Every acquire gate except the host and the memory budget. Returns (exit, text) to refuse, else None."""
    queue, holders = state["queue"][args.cls], state[args.cls]
    entry = next((q for q in queue if q["id"] == args.id), {})
    expected = getattr(args, "grant_request", None)
    if expected is not None and (entry_tuple(entry), entry.get("since")) != expected:
        return 3, f"request changed or left the queue; check events --id {shlex.quote(args.id)}"
    if any(h["id"] == args.id for h in holders):
        return 0, "already held"
    hold = state.get("admission", {}).get(args.cls)
    if hold:
        return 3, json.dumps({"admission_hold": {args.cls: hold}})
    why = over_limit(args.cls, entry.get("project") or project_key(args.worktree)[0], args.minutes)
    if why:
        return 2, why
    ahead = blocked_by(queue, args.id)
    if ahead:
        return 3, json.dumps({"queued_ahead": ahead})
    cap = machine["maxSlots"].get(args.cls)
    if cap and len(holders) >= cap:
        return 3, json.dumps({"max_slots": cap, "held": holders})
    for other, spec in registry(machine).items():
        secs = (spec.get("settle") or {}).get(args.cls, 0)
        for h in state[other] if secs else []:
            left = secs - (now() - dt.datetime.fromisoformat(h["grantedAt"])).total_seconds()
            if left > 0:
                return 3, json.dumps({"settling": int(left), "after": h["id"], "class": other})
    return None


def coordinator_holds_grant(args, queued):
    """Only an unqueued direct acquire can designate the coordinator as holder."""
    if queued or getattr(args, "cmd", None) != "acquire" or args.holder.partition(" ")[0] != args.coordinator:
        return False
    members = load_roster()["members"].get(args.coordinator, [])
    return not any(m["name"] == args.coordinator and m.get("status") != "done" for m in members)


def acquire_cmd(args):
    """Check the queue, cap, settle and length; run the host check without the lock; then
    check again under the lock (another grant may have landed) and the memory budget.
    A pool class skips the host and budget gates and assigns a resource instead."""
    if pool_spec(args.cls):
        return pool_acquire_cmd(args)
    lock()
    try:
        refused = acquire_checks(args, load(), load_machine())
    finally:
        unlock()
    if refused:
        print(refused[1])
        return refused[0]
    calm, line = host_check()
    if not calm:
        print(json.dumps({"host": line}))
        log(f"refuse {args.cls} {args.coordinator} {args.id} host BUSY")
        return 5
    lock()
    try:
        state, machine = load(), load_machine()
        refused = acquire_checks(args, state, machine)
        if refused:
            print(refused[1])
            return refused[0]
        queue, holders = state["queue"][args.cls], state[args.cls]
        entry = next((q for q in queue if q["id"] == args.id), {})
        expect = getattr(args, "auto_expect", None)
        if expect and (entry_tuple(entry) != expect or entry.get("hold") or entry.get("review")
                       or not auto_entry(entry, machine, load_roster(), args.cls)):
            print(json.dumps({"auto_stale": args.id}))
            log(f"refuse {args.cls} {args.coordinator} {args.id} auto grant: entry changed, held, reviewed or auto is off")
            return 7
        key = entry.get("project") or project_key(args.worktree)[0]
        asked_gib, asked_cpus = args.gib or entry.get("gib"), args.cpus or entry.get("cpus")
        why = None if args.accept_size else undersized(args.cls, key, asked_gib, machine["sizeMargin"])
        if why:
            print(json.dumps({"undersized": why}))
            log(f"refuse {args.cls} {args.coordinator} {args.id} {why}")
            return 6
        proj = load_project(key)
        gib = asked_gib or class_peak(proj, args.cls)
        cpus = asked_cpus or class_peak(proj, args.cls, "cpus")
        b = budget(state, machine)
        for kind, need, free, limit, unit in (("memory", gib, b["freeGiB"], b["limitGiB"], "GiB"),
                                              ("cpu", cpus, b["freeCpus"], b["limitCpus"], "cores")):
            if need > free:
                why = f"needs {need:g} {unit}, {free:g} {unit} free of {limit:g} {unit} budget"
                print(json.dumps({kind: why, "held": [h["id"] for c in class_names(machine) for h in state[c]]}))
                log(f"refuse {args.cls} {args.coordinator} {args.id} {why}")
                return 4
        state["queue"][args.cls] = [q for q in queue if q["id"] != args.id]
        t = now()
        holders.append({
            "coordinatorHeld": coordinator_holds_grant(args, entry),
            "coordinator": args.coordinator,
            "holder": args.holder,
            "id": args.id,
            "worktree": args.worktree,
            "project": key,
            "gib": gib,
            "cpus": cpus,
            "commands": args.commands or entry.get("commands"),
            "grantedAt": t.isoformat(),
            "expiresAt": (t + dt.timedelta(minutes=args.minutes)).isoformat(),
        })
        if args.measure:
            os.makedirs(PEAKS, exist_ok=True)
            proc = subprocess.Popen(
                [sys.executable, "-I", os.path.abspath(__file__), "measure-peak", "--id", args.id, "--worktree", args.worktree],
                stdin=subprocess.DEVNULL, stdout=open(os.path.join(PEAKS, f"{args.id}.log"), "a"), stderr=subprocess.STDOUT,
                start_new_session=True,
            )
            holders[-1]["measurePid"] = proc.pid
        save(state, machine)
        log(f"acquire {args.cls} {args.coordinator} {args.id} {args.holder} until {holders[-1]['expiresAt']} "
            f"({gib:g} GiB, {round(b['freeGiB'] - gib, 1)} GiB left; {cpus:g} cores, {round(b['freeCpus'] - cpus, 1)} cores left"
            + (", size accepted" if args.accept_size else "") + ")")
        return 0
    finally:
        unlock()


def pool_pick(state, cls, spec, entry=None):
    """The resource to assign: a free running one, else a stopped one; never one that is held or
    busy with an operation. Returns (resource, None), or (None, why): settling (one is busy;
    retry), exhausted (the pool is at max), none_free (no create command), create, blocked
    (UNREACHABLE_BLOCK resources failed as unreachable: the server's ssh is likely broken, and a
    new resource would fail the same way), or unavailable (the entry names one exact resource
    that cannot be assigned now).
    An entry that names a resource (wantResource) gets exactly that one, or unavailable: no other
    resource, no create. An entry with prefer takes a matching resource first (free, then
    stopped), then waits for a busy one, then creates one (it gets the preference), and only
    then takes a non-matching one.
    An entry with minFreeGiB takes only a resource whose last healthy check (record_health) had that much free
    disk, or one never checked; the grant checks it again. It creates one when none qualifies, except after a
    resource created for it was still under the floor (createdShort): then it waits (short)."""
    entry = entry or {}
    pool = state["resources"][cls]
    held = {h.get("resource") for h in state[cls]}

    def free(r):
        return not r.get("op") and r["name"] not in held

    need = entry.get("minFreeGiB")

    def fits(r):
        return not need or not isinstance(r.get("freeGiB"), (int, float)) or r["freeGiB"] >= need

    def first(states, match=None):
        for want in states:
            for r in pool:
                if r["state"] == want and free(r) and fits(r) and (match is None or match(r)):
                    return r
        return None

    if entry.get("wantResource"):
        r = find_resource(state, cls, entry["wantResource"])
        if r and r["state"] in ("free", "stopped") and free(r):
            return r, None
        return None, "unavailable"
    blocked = sum(r["state"] == "failed" and r.get("failReason") == "unreachable" for r in pool) >= UNREACHABLE_BLOCK
    prefer = entry.get("prefer") or {}
    if prefer:
        r = first(("free", "stopped"), lambda r: prefer_matches(r.get("info"), prefer))
        if r:
            return r, None
        if any(r.get("op") or r["state"] in BUSY_STATES for r in pool):
            return None, "settling"
        if spec.get("create") and not blocked and not (spec.get("max") and len(pool) >= spec["max"]):
            return None, "create"
    r = first(("free", "stopped"))
    if r:
        return r, None
    if any(r.get("op") or r["state"] in BUSY_STATES for r in pool):
        return None, "settling"
    if spec.get("max") and len(pool) >= spec["max"]:
        return None, "exhausted"
    if need and entry.get("createdShort") and spec.get("create"):
        return None, "short"
    if blocked and spec.get("create"):
        return None, "blocked"
    return None, "create" if spec.get("create") else "none_free"


UNREACHABLE_BLOCK = 2  # resources failed as unreachable that stop the pool from creating more


def pool_acquire_cmd(args):
    """Grant a pool class: assign a free resource, start a stopped one, or create one when
    none exists. The start or create command runs without the lock (it can take minutes);
    the entry keeps its queue place and the resource holds an op token meanwhile, so no other
    command touches it. After the command the token is checked again under the lock: a resource
    that was reset or removed meanwhile is not written. With a health command, every grant checks
    the resource first; an unhealthy one is marked failed, not granted (exit 8; the pool upkeep
    deletes it). The holder record names the resource; the member's await-grant prints it."""
    cls, spec, machine = args.cls, pool_spec(args.cls), load_machine()
    lock()
    try:
        state = load()
        refused = acquire_checks(args, state, machine)
        if refused:
            print(refused[1])
            return refused[0]
        queued = next((q for q in state["queue"][cls] if q["id"] == args.id), None)
        entry = queued or {}
        expect = getattr(args, "auto_expect", None)
        if expect and (entry_tuple(entry) != expect or entry.get("hold") or entry.get("review")
                       or not auto_entry(entry, machine, load_roster(), cls)):
            print(json.dumps({"auto_stale": args.id}))
            return 7
        gone = queued and queued.get("wantResource") and not find_resource(state, cls, queued["wantResource"])
        if gone:  # the pinned resource left the pool: it never comes back, so take any eligible one
            pinned = queued.pop("wantResource")
            save(state, machine)
            log(f"pin-dropped {cls} {args.id} resource={pinned} (left the pool)")
            dropped = (f"PIN-DROPPED {cls} {args.id}: {pinned} left the pool, so the request now takes any eligible "
                       f"resource. Do not rely on files that were on {pinned}.")
            say("pool", dropped, args.coordinator)
            threading.Thread(target=tell_member, args=("pool", args.coordinator,
                             (queued.get("holder") or "").partition(" ")[0], dropped)).start()  # not under the lock; not a daemon, so a CLI run waits for it
        res, why = pool_pick(state, cls, spec, queued)
        if why in ("settling", "exhausted", "none_free", "unavailable", "blocked", "short"):
            listing = [{"name": r["name"], "state": r["state"]} for r in state["resources"][cls]]
            if why == "unavailable":
                print(json.dumps({"resource_unavailable": entry["wantResource"], "resources": listing}))
            else:
                print(json.dumps({"resources_" + why: listing}))
            return 3
        if res is None:
            res = {"name": f"pending-{args.id}", "info": {}}
            state["resources"][cls].append(res)
            action, token = "create", begin_op(res, "create", "creating", args.id)
        else:
            res["prior"] = res["state"]
            action = "start" if res["state"] == "stopped" else "assign"
            token = begin_op(res, action, "assigning", args.id)
        entry["assigning"] = {"create": "creating a resource", "start": f"starting {res['name']}", "assign": f"assigning {res['name']}"}[action]
        placeholder, info = res["name"], res.get("info")
        prefer = entry.get("prefer") or {}
        save(state, machine)
        log(f"resource {action} {cls} {placeholder} for={args.id}")
    finally:
        unlock()
    ok, out, err = True, "", ""
    if action == "create":
        box, env = {}, pool_env(cls, "", None, args.id, args.worktree, prefer)  # here: it reads the client's environment
        maker = threading.Thread(target=lambda: box.update(r=pool_run(spec["create"], env)), daemon=True)
        maker.start()
        switched = None
        while maker.is_alive() and not switched:
            maker.join(10)
            if maker.is_alive():
                switched = claim_free_midcreate(args, cls, spec, queued)
        if switched:
            # A resource came free while the create ran: take it, and let the create finish into the pool.
            threading.Thread(target=finish_create, args=(maker, box, cls, placeholder, token, args.id), daemon=True).start()
            log(f"resource create {cls} {placeholder} for={args.id} continues in the background; assign {switched[0]} instead")
            action, (placeholder, token, info) = "assign", switched
        else:
            ok, out, err = box["r"]
    elif action == "start" and spec.get("start"):
        ok, out, err = pool_run(spec["start"], pool_env(cls, placeholder, info, args.id, args.worktree, prefer))
    name, new_info, made = placeholder, info, None
    if action == "create":
        got = pool_info(out)
        if got[0] and ok:
            name, new_info = got
        elif got[0]:
            made = got  # the create failed after it made this resource: keep it, failed, so the upkeep deletes it
        elif ok:
            ok, err = False, "create printed no JSON object with a valid name"
    if action == "create" and ok:  # a fresh resource can carry its image's leftovers, for example a build cache
        post_clean(cls, name, new_info, args.id, args.worktree, "after create")
    # Every grant checks free disk and memory first, an assign too: a free resource can be full from its last holder.
    health, facts = health_run(cls, name, new_info, args.id, args.worktree) if ok else ("none", None)
    need, short = entry.get("minFreeGiB"), None
    if health == "ok" and need and isinstance(facts.get("freeGiB"), (int, float)) and facts["freeGiB"] < need:
        if action != "create" and post_clean(cls, name, new_info, args.id, args.worktree, "under the request's floor"):
            health, facts = health_run(cls, name, new_info, args.id, args.worktree)
        if health == "ok" and isinstance(facts.get("freeGiB"), (int, float)) and facts["freeGiB"] < need:
            short = facts
    unhealthy = health in ("failed", "unreachable")
    kept = health in ("stopped", "host")  # never granted, never failed: stopped is started at a later grant
    restart = health == "restart"  # the env failed, the resource's checks pass: stop it once (failed_restart)
    stopped, stop_err = failed_restart(cls, name, new_info, token) if restart else (None, None)
    if unhealthy or kept or restart:
        ok, err = False, f"health check {health}: {facts}"
    elif short:
        ok, err = False, f"only {short['freeGiB']:g} GiB free on {name}, under the request's {need:g} GiB"
    held, event, low = False, None, None
    lock()
    try:
        state, machine = load(), load_machine()
        pool = state["resources"][cls]
        res = op_current(state, cls, placeholder, token)
        entry = next((q for q in state["queue"][cls] if q["id"] == args.id), None)
        if entry:
            entry.pop("assigning", None)
        problem = None if ok else f"{action} failed: {err}"
        if res is None:
            problem = f"{placeholder} was reset or removed while {action} ran"
            if action == "create" and (ok or unhealthy or kept or restart) and not find_resource(state, cls, name):
                pool.append({"name": name, "info": new_info})  # the VM exists: keep it, free (failed when unhealthy)
                set_state(pool[-1], "stopped" if health == "stopped" else "free")
                if unhealthy or restart:
                    mark_failed(pool[-1], "unreachable" if health == "unreachable" else "health", facts)
            elif made and not find_resource(state, cls, made[0]):
                pool.append({"name": made[0], "info": made[1]})
                set_state(pool[-1], "free")
                mark_failed(pool[-1], "create", err)
        elif ok and action == "create" and any(r["name"] == name and r is not res for r in pool):
            problem = f"create returned {name}, which the pool already has"
        if not problem and queued and entry is None:
            problem = f"{args.id} left the queue during the assignment"
        if not problem:
            refused = acquire_checks(args, state, machine)
            problem = refused and refused[1]
        if problem:
            if res is not None:
                if restart:
                    res.update(name=name, info=new_info)
                    res.pop("prior", None)
                    event, low = failed_restart_end(state, cls, res, stopped,
                                                    facts if stopped is not False else f"{facts}; stop failed: {stop_err}")
                    log(f"resource {event} {cls} {name} for={args.id} detail={json.dumps(facts)}"
                        + (f" stop={json.dumps(stop_err)}" if stopped is not True and stop_err else ""))
                elif unhealthy:  # never granted; the pool upkeep deletes it, unless unreachable (not in FAIL_DELETE)
                    res.update(name=name, info=new_info)
                    res.pop("prior", None)
                    mark_failed(res, "unreachable" if health == "unreachable" else "health", facts)
                    log(f"resource failed {cls} {name} for={args.id} reason={health} detail={json.dumps(facts)}")
                elif short:  # healthy for the pool, too small for this request: free, and the next pick skips it
                    res.update(name=name, info=new_info)
                    res.pop("prior", None)
                    record_health(res, short)
                    end_op(res, "free")
                    if action == "create" and entry is not None:
                        entry["createdShort"] = short["freeGiB"]  # do not create more for this floor
                    log(f"resource short {cls} {name} for={args.id} free={short['freeGiB']:g} GiB need={need:g} GiB")
                    if action == "create":
                        say("pool", f"POOL-SHORT {cls} {args.id}: a new resource has only {short['freeGiB']:g} GiB free after "
                                    f"its clean, under the request's {need:g} GiB; it waits for a resource that fits "
                                    f"(lower --min-free-gib, or free disk on one)", args.coordinator)
                elif kept:  # a stopped resource waits for a start; on a host fault the resource was not checked
                    res.update(name=name, info=new_info)
                    res.pop("prior", None)
                    end_op(res, health if health == "stopped" else "free")
                    log(f"resource health-{health} {cls} {name} for={args.id} detail={json.dumps(facts)}")
                elif action == "create" and made and not any(r["name"] == made[0] and r is not res for r in pool):
                    res.update(name=made[0], info=made[1])
                    res.pop("prior", None)
                    mark_failed(res, "create", err)
                    log(f"resource failed {cls} {made[0]} for={args.id} reason=create detail={json.dumps(err)}")
                elif action == "create" and not ok:
                    pool.remove(res)
                elif not ok:
                    mark_failed(res, action, err)  # a failed start: the pool upkeep deletes it, and the next grant creates one
                else:
                    if action == "create":
                        res.update(name=name, info=new_info)
                    res.pop("prior", None)
                    end_op(res, "free")
            held = health == "host" and host_hold(state, cls, facts)
            save(state, machine)
            log(f"refuse {cls} {args.coordinator} {args.id} resource {problem}")
            if held:
                host_held(cls, name, facts, f"for={args.id}")
            if low:
                say("pool", low)
            print(json.dumps({"resource_error": problem}))
            return 8
        res.pop("prior", None)
        res.pop("restartedAt", None)  # healthy again after a restart
        res.update(name=name, info=new_info)
        if health == "ok":
            record_health(res, facts)
            clear_short(state, cls, res.get("freeGiB"))
        end_op(res, "free")
        key = (entry or queued or {}).get("project") or project_key(args.worktree)[0]
        t = now()
        state["queue"][cls] = [q for q in state["queue"][cls] if q["id"] != args.id]
        state[cls].append({
            "coordinatorHeld": coordinator_holds_grant(args, queued or entry),
            "coordinator": args.coordinator, "holder": args.holder, "id": args.id, "worktree": args.worktree,
            "project": key, "gib": 0, "cpus": 0, "commands": args.commands or (queued or {}).get("commands"),
            "resource": name, "resourceInfo": {**(new_info or {}), **(facts if health == "ok" else {})},
            **({"prefer": prefer} if prefer else {}),  # a re-queue after a failed recycle keeps it
            **({"minFreeGiB": need} if need else {}),
            "grantedAt": t.isoformat(), "expiresAt": (t + dt.timedelta(minutes=args.minutes)).isoformat(),
        })
        save(state, machine)
        log(f"acquire {cls} {args.coordinator} {args.id} {args.holder} until {state[cls][-1]['expiresAt']} resource={name}")
        return 0
    finally:
        unlock()


def claim_free_midcreate(args, cls, spec, queued):
    """While a create runs for args.id: claim a resource that came free (not one to start: that also takes
    time), as pool_pick would for the entry. Returns (name, token, info), or None."""
    lock()
    try:
        state, machine = load(), load_machine()
        entry = next((q for q in state["queue"][cls] if q["id"] == args.id), None)
        if queued and entry is None:
            return None
        res, why = pool_pick(state, cls, spec, entry or queued)
        if res is None or why or res["state"] != "free":
            return None
        res["prior"] = res["state"]
        token = begin_op(res, "assign", "assigning", args.id)
        if entry:
            entry["assigning"] = f"assigning {res['name']}"
        save(state, machine)
        return res["name"], token, res.get("info")
    finally:
        unlock()


def post_clean(cls, name, info, lease_id, worktree, why):
    """Run the class's clean command on resource name (it holds an op token: busy, so nothing else takes it),
    without the lock, and log the result. Returns True when the clean ran and succeeded."""
    cleaned = clean_run(cls, name, info, lease_id, worktree)
    if cleaned is None:
        return False
    if cleaned[0]:
        log(f"resource cleaned {cls} {name} before={cleaned[1].get('freeBeforeGiB')} GiB after={cleaned[1].get('freeAfterGiB')} GiB "
            f"({why}) for={lease_id}")
        return True
    log(f"resource clean-failed {cls} {name} ({why}) error={json.dumps(cleaned[1])} for={lease_id}")
    return False


def finish_create(maker, box, cls, placeholder, token, lease_id):
    """Wait for a create that a grant left for a free resource, then put the new resource in the pool, free
    (or drop the placeholder when the create failed). Writes only the state and the events log."""
    maker.join()
    ok, out, err = box.get("r") or (False, "", "no result")
    name, info = pool_info(out)
    if ok and name:
        post_clean(cls, name, info, lease_id, None, "after create")
    lock()
    try:
        state, machine = load(), load_machine()
        pool = state["resources"][cls]
        res = op_current(state, cls, placeholder, token)
        if name and not any(r["name"] == name and r is not res for r in pool):
            if res is None:
                pool.append({"name": name, "info": info})
                res = pool[-1]
                set_state(res, "free")
            else:
                res.update(name=name, info=info)
            if ok:
                end_op(res, "free")
                log(f"resource created {cls} {name} for={lease_id} (background; free)")
            else:  # the create failed after it made this resource: the upkeep deletes it
                mark_failed(res, "create", err)
                log(f"resource failed {cls} {name} for={lease_id} reason=create (background) detail={json.dumps(err)}")
        else:
            if res is not None:
                pool.remove(res)
            log(f"resource create-failed {cls} {placeholder} for={lease_id} (background) error={json.dumps(err or 'no valid name')}")
        save(state, machine)
    finally:
        unlock()


def resource_cmd(args):
    """list, add, mark and remove: the pool of a class. The caller does not hold the lock.
    add registers an existing resource; mark and remove change one that nobody holds and that
    has no operation running; remove --delete claims it (op delete, state deleting), runs the
    class's delete command without the lock, then removes it, or marks it failed when delete failed."""
    spec = pool_spec(args.cls)
    if not spec:
        print(f"{args.cls} has no pool; set one with config set-class {args.cls} --pool-create ...")
        return 2
    lock()
    try:
        state, machine = load(), load_machine()
        pool = state["resources"][args.cls]
        held = {h.get("resource"): h["id"] for h in state[args.cls]}
        if args.rcmd == "list":
            for r in pool:
                why = "" if r["state"] != "failed" else (
                    f"({r['failReason']}: {r.get('failDetail', '')})" if r.get("failReason") in FAIL_DELETE else
                    f"(quarantined: {r.get('failReason') or 'no reason'}{': ' + r['failDetail'] if r.get('failDetail') else ''})")
                print(f"{r['name']} {r['state']}{why}" + (f" held by {held[r['name']]}" if r["name"] in held else "")
                      + f" {json.dumps(r.get('info', {}))}")
            return 0
        res = find_resource(state, args.cls, args.name)
        if args.rcmd == "add":
            if not RESOURCE_NAME.match(args.name):
                print(f"{args.name} is not a valid resource name")
                return 2
            if res:
                print(f"{args.name} is already in the {args.cls} pool")
                return 3
            res = {"name": args.name, "info": json.loads(args.info or "{}")}
            set_state(res, args.state)
            pool.append(res)
        elif res is None:
            print(f"{args.name} is not in the {args.cls} pool")
            return 3
        elif args.name in held:
            print(f"{args.name} is held by {held[args.name]}; wait for its release")
            return 3
        elif res.get("op") or res["state"] in BUSY_STATES:
            print(f"{args.name} is {res['state']} ({(res.get('op') or {}).get('kind', 'unknown')} running); wait for it to finish")
            return 3
        elif args.rcmd == "mark":
            set_state(res, args.state)
            if args.state == "failed":
                res["failReason"], res["failDetail"] = "manual", f"by {args.by}"  # the pool upkeep deletes it
        elif args.delete and spec.get("delete"):
            token, info = begin_op(res, "delete", "deleting"), res.get("info")
            save(state, machine)
            unlock()
            try:
                outcome, err = delete_claimed(args.cls, args.name, token, info)
            finally:
                lock()
            if outcome == "reset":
                print(f"{args.name} was reset while delete ran; check the VM, then add or remove it")
                return 8
            if outcome == "failed":
                print(f"delete failed: {err}")
                log(f"resource delete-failed {args.cls} {args.name} by={args.by}")
                return 8
            log(f"resource {args.rcmd} {args.cls} {args.name} by={args.by}")  # delete_claimed saved the removal
            return 0
        else:
            pool.remove(res)
        save(state, machine)
        log(f"resource {args.rcmd} {args.cls} {args.name} by={args.by}")
        return 0
    finally:
        unlock()


# ---------------------------------------------------------------- host


def host_check():
    """Admission gate: two swap-out samples, load and the disk floor, with the machine
    config's numbers only. Returns (calm, line)."""
    cfg = load_machine()
    interval = int(cfg["swapIntervalS"])
    max_swap = int(cfg["maxSwapouts"])
    max_load = (os.cpu_count() or 1) * float(cfg["loadPerCore"])
    calm, parts = True, []
    for i in (1, 2):
        a = swapouts()
        nap(interval)
        b = swapouts()
        d = b - a if a is not None and b is not None and b >= a else None
        parts.append(f"sample{i} swapouts/{interval}s={d if d is not None else '?'}")
        calm = calm and d is not None and d < max_swap
    load1 = os.getloadavg()[0]
    calm = calm and load1 < max_load
    free = shutil.disk_usage("/").free / 2**30
    disk = "blocked" if free < cfg["diskFloorGiB"] else "alarm" if free < cfg["diskAlarmGiB"] else "ok"
    calm = calm and disk != "blocked"
    free_pct = memory_free_pct()
    parts += [
        f"load1={load1:.2f}", f"max_load={max_load:g}", f"disk_free_GiB={free:.1f}",
        f"disk_floor_GiB={cfg['diskFloorGiB']:g}", f"disk_alarm_GiB={cfg['diskAlarmGiB']:g}",
        f"disk={disk}", f"memory_free={str(free_pct) + '%' if free_pct is not None else '?'}",
        f"verdict={'CALM' if calm else 'BUSY'}",
    ]
    return calm, " ".join(parts)


def host_check_cmd(args):
    calm, line = host_check()
    print(line)
    return 0 if calm else 1


def calm_wait_cmd(args):
    """Block until two calm samples, print one CALM line. Run in the background."""
    if args.settle:
        nap(args.settle)
    while True:
        calm, line = host_check()
        if calm:
            print(f"CALM {time.strftime('%H:%M:%SZ', time.gmtime())} {line}", flush=True)
            return 0
        nap(args.retry)


def measure_peak_cmd(args):
    """While ID holds a lease, sum RSS and %CPU of processes working in the worktree; keep
    the max of each in peaks/<id>.gib and peaks/<id>.cpus for release. RSS counts shared
    pages twice, and %CPU is a short decaying average, so both err high."""
    os.makedirs(PEAKS, exist_ok=True)
    peak = {"gib": 0.0, "cpus": 0.0}
    nap(2)
    while any(h["id"] == args.id for c in class_names() for h in load()[c]):
        pids = worktree_pids(args.worktree)
        if pids:
            rss, cpu = 0, 0.0
            for line in run(["ps", "-o", "rss=,%cpu=", "-p", ",".join(pids)]).splitlines():
                f = line.split()
                if len(f) == 2 and f[0].isdigit():
                    rss += int(f[0])
                    cpu += float(f[1].replace(",", "."))
            for kind, value in (("gib", round(rss / 2**20, 1)), ("cpus", round(cpu / 100, 1))):
                if value > peak[kind]:
                    peak[kind] = value
                    with open(os.path.join(PEAKS, f"{args.id}.{kind}"), "w") as out:
                        out.write(str(value))
        nap(args.interval)
    print(f"peak {args.id} {peak['gib']} GiB {peak['cpus']} cores")
    return 0


def drain_check_cmd(args):
    """Report what a released lease left behind: processes working in the worktree (with
    their listeners, except agent session processes), listeners on the given ports, and
    processes matching each --process pattern (for example a tunnel or a browser started
    for the run). Exit 0 when nothing is left, 1 otherwise. It only reports; it never kills."""
    left = drain(args.worktree, args.port or [], args.process or [])
    for line in left:
        print(f"  {line}")
    print(f"{'drained' if not left else 'not drained'}: {len(left)} left for {args.worktree}")
    return 0 if not left else 1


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
                ("leases", lambda: round_leases(me)),
                (f"members silent {args.stale_minutes} min", lambda: round_stale(args.stale_minutes, args.open_hours if args.open else None,
                                                                                  me if args.active_only else None)),
                ("sessions", lambda: round_sessions(me, args.active_only)),
                (f"streams without todo progress {args.stream_minutes} min", lambda: round_streams(me, args.stream_minutes)),
                (f"inbox since {since[:19] + 'Z' if since else 'ever'}", lambda: round_inbox(me, since)),
                ("votes", lambda: main(["vote", "list"])), ("prs", lambda: round_prs(me, args.open, args.open_hours))]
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
    else:
        rules = []
        for scope in [None] + ([root] if root else []):
            entries = (read_json(memory_path(scope)[0]) or {}).get("entries") or []
            rules += [e["text"] for e in entries if e.get("kind", "rule") == "rule"]
        if rules:
            lines.append("Rules from my memory" + ("" if root else " (machine only; give --project-root for project rules)") + ":")
            lines += [f"- {r}" for r in rules]
    leases = roster.get("leases") == "on"
    if not scout:
        lines.append(f"Leases are {'on' if leases else 'off'}.")
    if leases and not scout:
        machine = load_machine()
        proj = load_project(project_key(root)[0]) if root else None
        lines.append(f"LEASES ON — {me} grants these classes (puppet skill, section 5):")
        for cls in class_names(machine):
            spec = registry(machine)[cls]
            row = f"{cls} — {spec.get('description', '')}"
            if proj:
                pc = proj["classes"][cls]
                sug = suggested_minutes(proj, cls)
                row += (f" — max {pc['maxMinutes'] or 'no limit'} min" + (f" (suggested {sug})" if sug else "")
                        + f" — peak {class_peak(proj, cls)} GiB, {class_peak(proj, cls, 'cpus')} cores")
            lines.append(row)
        lines.append("You size each run: --minutes, and --gib and --cpus when you know them (puppet skill, section 5). "
                     "Choose the smallest time that finishes the whole current unit of work; do not cut a unit to fit "
                     "the suggested time. Split only runs longer than the limit. I charge what you ask and refuse a size "
                     "below my observed peak unless you tell me why the run is smaller.")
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
    state = load()
    mine = [f"{c} {e['id']}" for c in class_names() for e in state[c] + state["queue"][c]
            if e.get("coordinator") == coord and e.get("holder", "").partition(" ")[0] == m["name"]]
    if mine:
        problems.append(f"lease or queue entries: {', '.join(mine)}; release them or ask {coord} to drop them")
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
        upsert_task(me, args.name, {"phase": "Idle", "kind": "ok", "latest": f"Wakes on: {args.wake.strip()}"[:200]})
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


def grant_cmd(args):
    """acquire for a queued request, from its id alone: class, holder, worktree, minutes, size and commands
    come from the entry. Only the entry's coordinator grants it."""
    state = load()
    hit = [(c, q) for c in class_names() for q in state["queue"][c] if q["id"] == args.id]
    if not hit:
        for cls in class_names():
            for held in state[cls]:
                if held["id"] == args.id:
                    owner = held["coordinator"]
                    expiry = held["expiresAt"]
                    if dt.datetime.fromisoformat(expiry) <= now():
                        print(f"{cls} {args.id} expired at {expiry}")
                        return 3
                    print(f"{cls} {args.id} is already held by {held['holder']} under {owner} until {expiry}")
                    if owner != args.coordinator:
                        return 3
                    print("Before sending a delayed grant notice, confirm this lease is still held and unexpired.")
                    return 0
        print(f"{args.id} is neither queued nor held; check events --id {shlex.quote(args.id)}")
        return 3
    c, q = hit[0]
    if q["coordinator"] != args.coordinator:
        print(f"{args.id} is {q['coordinator']}'s request; only {q['coordinator']} grants it")
        return 3
    if not q.get("minutes") or not q.get("worktree"):
        print(f"{args.id} has no minutes or worktree; the member sets them with puppet.py request again")
        return 2
    ns = argparse.Namespace(cls=c, coordinator=q["coordinator"], holder=q["holder"], id=q["id"], worktree=q["worktree"],
                            minutes=q["minutes"], gib=q.get("gib"), cpus=q.get("cpus"), accept_size=args.accept_size,
                            commands=q.get("commands"), measure=True, grant_request=(entry_tuple(q), q.get("since")))
    print(f"granting {c} {q['id']} to {q['holder'][:60]} ({q['minutes']} min)")
    return acquire_cmd(ns)


def auto_grants():
    """In the server, forever: one worker per lease class (auto_class), started for each class in the
    registry. A slow grant, such as a pool resource that is created or started, then holds only its own
    class: a VM create once kept every BUILD head waiting for 7 minutes with free capacity."""
    workers, ctx = {}, dict(RUN.__dict__)
    while True:
        try:
            for c in class_names(load_machine()):
                if c not in workers or not workers[c].is_alive():
                    workers[c] = threading.Thread(target=auto_class, args=(c, ctx), daemon=True, name=f"auto-{c}")
                    workers[c].start()
        except Exception as exc:  # keep granting; the server log shows the failure
            print(f"auto grants failed: {exc!r}", file=sys.stderr, flush=True)
        nap(10)


def coordinator_wait(q, c, machine, roster):
    """(kind, text) when queue entry q of class c waits for its own coordinator, so the auto grant cannot take it;
    else None. Host, budget, slot, settle and admission refusals are not coordinator waits: they pass by
    themselves, and passing over a large entry for them would starve it."""
    if q.get("review"):
        return "review", "marked for review; grant it with acquire, or clear the review"
    if not q.get("minutes") or not q.get("worktree"):
        return "incomplete", "needs minutes and a worktree; set them with wait, then acquire"
    if not auto_entry(q, machine, roster, c):
        return "manual", "its class and stream are not on auto; grant it with acquire"
    key = q.get("project") or project_key(q["worktree"])[0]
    why = over_limit(c, key, q["minutes"])
    if why:
        return "limit", why
    if not registry(machine)[c].get("pool"):
        why = undersized(c, key, q.get("gib"), machine["sizeMargin"])
        if why:
            return "undersized", f"{why}; or grant it with acquire --accept-size"
    return None


def mark_stalls(c):
    """Under the lock, walk the ready entries of class c from the front and mark each one that waits for its own
    coordinator (coordinator_wait) with the reason and since when. The mark is stalled once the entry waited the
    class's stallMinutes, or at once when its coordinator is not live; 0 turns stalls off. The walk stops at the
    first entry that is not stalled: that entry is the head (queue_head). A stalled entry keeps its place, and
    acquire and the auto grant pass over it (blocked_by), so one coordinator cannot hold up the queue. The mark
    goes when the reason clears; it restarts when the reason or the entry changes, or when the coordinator is live
    again before the time is up. Each new stall sends its coordinator one AUTO-STALLED."""
    sends = []
    lock()
    try:
        machine, roster, state = load_machine(), load_roster(), load()
        limit = registry(machine)[c].get("stallMinutes", STALL_MINUTES)
        t, changed = now(), False
        for q in state["queue"][c]:
            if q.get("hold"):
                continue
            wait = coordinator_wait(q, c, machine, roster) if limit else None
            mark = q.get("stall")
            if not wait:
                if mark:
                    q.pop("stall")
                    changed = True
                    log(f"stall clear {c} {q['coordinator']} {q['id']}")
                break
            kind, why = wait
            entry = list(entry_tuple(q))
            if not mark or mark["kind"] != kind or mark["entry"] != entry:
                mark = q["stall"] = {"kind": kind, "reason": why, "since": t.isoformat(), "entry": entry, "stalled": False}
                changed = True
            elif mark["reason"] != why:
                mark["reason"], changed = why, True
            waited = (t - dt.datetime.fromisoformat(mark["since"])).total_seconds() / 60
            gone = not live(roster["coordinators"].get(q["coordinator"]))
            now_stalled = gone or waited >= limit
            if now_stalled != mark["stalled"]:
                mark["stalled"], changed = now_stalled, True
                if now_stalled:
                    how = "its coordinator is not live" if gone else f"it waited {int(waited)} min for its coordinator"
                    log(f"stall {c} {q['coordinator']} {q['id']} kind={kind} {'not-live' if gone else f'waited={int(waited)}'}")
                    sends.append((q["coordinator"], f"AUTO-STALLED {c} {q['id']}: {how}: {why}. It keeps its place, "
                                  "but the auto grant now passes over it to the entries behind it until you act"))
                else:
                    log(f"stall lifted {c} {q['coordinator']} {q['id']}: coordinator live again")
            if not now_stalled:
                break
        if changed:
            save(state, machine)
    finally:
        unlock()
    for me, msg in sends:
        say("auto", msg, me)


RECLAIM_CHECK_S = 60  # how often one expired lease's worktree is checked for processes


def reclaim_expired(c, checked):
    """Release each lease of class c that expired more than the class's reclaimMinutes ago (reclaim_minutes;
    0 = never) and has no process left in its worktree (the drain count of watch's EXPIRED line; measure-peak
    does not count). A member whose waiter died never releases, and only it may; so the server does, as
    result fail, through the member's own release (run minutes, peaks, pool recycle and the event line).
    The coordinator and the member get one AUTO-RECLAIMED; the next head is then granted. A lease with a
    live process stays held: watch's EXPIRED alert covers it. checked: {(id, expiresAt): time of the last
    process check}, so each lease costs one check a minute. Returns the ids it released."""
    grace = reclaim_minutes(c)
    if not grace:
        return []
    import puppet  # the member's release; a sibling module, loaded on first use
    t, done = now(), []
    for h in load()[c]:
        over = (t - dt.datetime.fromisoformat(h["expiresAt"])).total_seconds() / 60
        key = (h["id"], h["expiresAt"])
        if over < grace or time.time() - checked.get(key, 0) < RECLAIM_CHECK_S:
            continue
        checked[key] = time.time()
        ignore = [h["measurePid"]] if h.get("measurePid") else []
        left = drain(h["worktree"], ignore=ignore) if h.get("worktree") else []
        if left:
            continue
        note = f"reclaimed by the server {int(over)} min after expiry: no process in the worktree"
        ns = argparse.Namespace(cls=c, id=h["id"], result="fail", note=note, peak_gib=None, peak_cpus=None,
                                port=[], process=[], ignore_pid=ignore, retire_vm=None)
        with captured() as buf:
            code = puppet.release(ns, reclaim=h)
        if code != 0:  # the member released it meanwhile
            continue
        done.append(h["id"])
        log(f"reclaim {c} {h['coordinator']} {h['id']} over={int(over)}")
        msg = (f"AUTO-RECLAIMED {c} {h['id']}: expired {int(over)} min ago with no process in its worktree, so the server "
               f"released it as fail and the queue moves on. Do not run under it; request again with a new id. "
               + " ".join(buf.getvalue().split())[:200])
        say("auto", msg, h["coordinator"])
        tell_member("auto", h["coordinator"], h["holder"].partition(" ")[0], msg)
    return done


def expiry_notice(c):
    """Tell the holder of each lease of class c that has just expired, once per expiry (toldAt, toldFor):
    extend or release. The coordinator sees the same lease in watch (EXPIRED) and in round."""
    t, due = now(), []
    lock()
    try:
        state, machine = load(), load_machine()
        for h in state[c]:
            if dt.datetime.fromisoformat(h["expiresAt"]) <= t and h.get("toldFor") != h["expiresAt"]:
                h["toldFor"], h["toldAt"] = h["expiresAt"], t.isoformat()
                due.append(dict(h))
        if due:
            save(state, machine)
    finally:
        unlock()
    for h in due:
        member = h["holder"].partition(" ")[0]
        msg = (f"LEASE EXPIRED {c} {h['id']} at {h['expiresAt'][11:16]}Z. Start no new command. Ask for more time "
               f"(puppet.py extend {c} --coordinator {h['coordinator']} --name {member} --id {h['id']} --minutes <n> "
               f"--reason \"<what still runs>\"), or release it now (puppet.py release {c} --id {h['id']} ...).")
        log(f"expiry-told {c} {h['coordinator']} {h['id']} holder={member}")
        tell_member("auto", h["coordinator"], member, msg)


def auto_class(c, ctx):
    """Every 2 s until c leaves the registry: reclaim expired idle leases of class c, then run auto_step."""
    RUN.__dict__.update(ctx)  # output to the server log, as in the thread that started this one
    seen, checked = None, {}
    while True:
        try:
            if c not in class_names(load_machine()):
                return
            expiry_notice(c)
            reclaim_expired(c, checked)
            seen = auto_step(c, seen)
        except Exception as exc:  # keep granting; the server log shows the failure
            print(f"auto grants {c} failed: {exc!r}", file=sys.stderr, flush=True)
        nap(2)


def auto_step(c, seen):
    """One pass of the auto grant for class c: mark stalls, then grant the head entry (queue_head) of each
    registered coordinator (live or not: the opt-in is the class or stream setting, not a heartbeat) by running
    acquire, for classes or streams with autoAcquire on. The entry's coordinator gets AUTO-GRANTED,
    AUTO-REFUSED or AUTO-SKIPPED in its inbox when the outcome changes. Exit 2 (over the limit) and 6
    (undersized) wait for the coordinator: this never splits a run or accepts a size, but after stallMinutes
    mark_stalls passes over the entry. Exit 7 means the entry changed during the host check; the final check
    under the lock revalidates the entry, its hold and review state and the auto opt-in. Other refusals retry
    on the next pass. Returns the new seen (the last outcome told, so it is told once)."""
    mark_stalls(c)
    machine, roster, state = load_machine(), load_roster(), load()
    q = queue_head(state["queue"][c])
    if not q or q["coordinator"] not in roster["coordinators"] or not auto_entry(q, machine, roster, c):
        return None
    me, key = q["coordinator"], (q["id"], q.get("minutes"), q.get("gib"), q.get("cpus"))
    if q.get("review"):
        if seen != (key, "review"):
            say("auto", f"AUTO-SKIPPED {c} {q['id']}: marked for review; grant it with acquire", me)
        return key, "review"
    if seen and seen[0] == key and seen[1] in (2, 6):
        return seen
    if not q.get("minutes") or not q.get("worktree"):
        if seen != (key, "incomplete"):
            say("auto", f"AUTO-REFUSED {c} {q['id']}: entry needs minutes and worktree; set them with wait, then acquire", me)
        return key, "incomplete"
    ns = argparse.Namespace(cls=c, coordinator=me, holder=q["holder"], id=q["id"], worktree=q["worktree"],
                            minutes=q["minutes"], gib=q.get("gib"), cpus=q.get("cpus"), accept_size=False,
                            commands=q.get("commands"), measure=True, auto_expect=entry_tuple(q))
    with captured() as buf:
        code = acquire_cmd(ns)
    if code == 0:
        say("auto", f"AUTO-GRANTED {c} {q['id']}", me)
        return None
    if seen != (key, code):
        say("auto", f"AUTO-REFUSED {c} {q['id']} exit {code}: {buf.getvalue().strip()[:300]}", me)
    return key, code


def pool_upkeep():
    """In the server, once a minute, for each pool class: stop an unheld running resource idle for
    stopAfterMinutes (release never stops: a stop is costly, and the next grant may come soon); act on a
    busy resource whose operation's process is gone (a crash or a server restart), at once, or past
    POOL_STUCK_MINUTES when the busy state has no operation record (a live operation is never touched): a
    dead create's placeholder goes, its queued request gets a new create, and its coordinator gets
    CREATE-LOST; any other dead op quarantines the resource as failed with reason dead-<op> (its remote
    command may still run), and its coordinator gets RESOURCE-QUARANTINED; delete an unheld failed resource (a
    failed start or health check, a release with --retire-vm, a manual mark) only when its reason is in
    FAIL_DELETE (another reason or none is quarantined);
    delete an unheld resource idle for the class's idleDeleteHours (both need a delete command; a failed
    delete marks it failed with reason delete, so it is tried once). The lease's coordinator gets POOL-EXPIRED in its inbox
    once per lease that expired over an hour ago while still holding a resource (never taken back). Each step
    claims the resource with an op token first, so it never runs the same step as a manual command."""
    warned = set()
    while True:
        try:
            pool_pass(warned)
        except Exception as exc:  # keep upkeep running; the server log shows the failure
            print(f"pool upkeep failed: {exc!r}", file=sys.stderr, flush=True)
        nap(60)


def pool_pass(warned, by="server"):
    t, machine = now(), load_machine()
    for cls, spec in registry(machine).items():
        pool = spec.get("pool")
        if not pool:
            continue
        idle, to_stop, failed, lost = [], [], [], []
        lock()
        try:
            state = load()
            held = {h.get("resource") for h in state[cls]}
            for r in list(state["resources"][cls]):
                age = (t - dt.datetime.fromisoformat(r.get("since") or t.isoformat())).total_seconds() / 60
                op = r.get("op") or {}
                dead = bool(op.get("pid")) and not op_live(op)  # its process is gone (a server restart): no need to wait
                if (op or r["state"] in BUSY_STATES) and (dead or age > POOL_STUCK_MINUTES and not op_live(op)):
                    if r["state"] == "creating":
                        state["resources"][cls].remove(r)
                        lid = op.get("for")
                        entry = next((q for q in state["queue"][cls] if q["id"] == lid), None)
                        if entry:
                            entry.pop("assigning", None)  # still queued: the next grant creates again
                        owner = entry or next((h for h in state[cls] if h["id"] == lid), None) or {}
                        lost.append((r["name"], r.get("since"), lid, lease_coordinator(state, cls, lid), bool(entry),
                                     owner.get("prefer") or {}))
                    else:
                        # The op's ssh session or remote command (a reset, a clean) can outlive its parent process, so
                        # a dead parent proves nothing on the resource: quarantine it, never grant it, until a
                        # coordinator checks it and marks it free (or failed, to delete it).
                        kind = op.get("kind") or r["state"]
                        r.pop("prior", None)
                        mark_failed(r, f"dead-{kind}", f"{kind} process gone after {age:.0f} min; check that its "
                                                        "remote command ended, then mark it free")
                        say("pool", f"RESOURCE-QUARANTINED {cls} {r['name']}: its {kind} process is gone; check that "
                                    f"its remote command ended, then resource mark {cls} --name {r['name']} --state free "
                                    f"(or --state failed to delete it)", lease_coordinator(state, cls, op.get("for")))
                    save(state, machine)
                    log(f"resource reset {cls} {r['name']} stuck {age:.0f} min by={by}"
                        + ("" if r["state"] == "creating" else f" reason={r.get('failReason')}"))
                elif op or r["state"] in BUSY_STATES or r["name"] in held:
                    continue
                elif r["state"] == "failed" and pool.get("delete") and r.get("failReason") in FAIL_DELETE:
                    failed.append(r["name"])  # user rule: "you manage vms, deleting and creating should be automatic"
                elif r["state"] in ("free", "stopped") and pool.get("idleDeleteHours") and pool.get("delete") \
                        and age > pool["idleDeleteHours"] * 60:
                    idle.append(r["name"])
                elif r["state"] == "free" and pool.get("stop") and pool.get("stopAfterMinutes") \
                        and age > pool["stopAfterMinutes"]:
                    to_stop.append(r["name"])
            for h in state[cls]:
                over = (t - dt.datetime.fromisoformat(h["expiresAt"])).total_seconds() / 60
                if h.get("resource") and over > 60 and (cls, h["id"]) not in warned:
                    warned.add((cls, h["id"]))
                    say("pool", f"POOL-EXPIRED {cls} {h['id']}: lease expired {over:.0f} min ago, still holds "
                                f"{h['resource']}; ask the holder to release", h["coordinator"])
        finally:
            unlock()
        for item in lost:
            create_lost(cls, pool, *item)
        for name in to_stop:
            stop_resource(cls, name)
        for name in failed + idle:
            resource_cmd(argparse.Namespace(rcmd="remove", cls=cls, name=name, by=by, delete=True, state="free", info=None))


def lease_coordinator(state, cls, lease_id):
    """The coordinator of a queued or held lease, else None (the message goes to every coordinator)."""
    rec = next((x for x in state["queue"][cls] + state[cls] if x["id"] == lease_id), None) if lease_id else None
    return (rec or {}).get("coordinator")


def create_lost(cls, pool, name, since, lease_id, coordinator, queued, prefer):
    """A create whose process died (a server restart) and whose placeholder the upkeep removed: the create
    may have made a resource that is not in the pool. The class's find command (optional) lists resources
    made since the create began; none is claimed, because a parallel create or one made by hand looks the
    same. The lease's coordinator gets CREATE-LOST with the candidates."""
    found = "no find command"
    if pool.get("find"):
        env = {**pool_env(cls, "", None, lease_id, None, prefer), "MOP_SINCE": since or ""}
        ok, out, err = pool_run(pool["find"], env, FIND_TIMEOUT)
        known = {r["name"] for r in load()["resources"][cls]}
        names = []
        for line in (out or "").splitlines():
            try:
                data = json.loads(line)
            except ValueError:
                continue
            if isinstance(data, dict) and isinstance(data.get("name"), str) and data["name"] not in known:
                names.append(data["name"])
        found = ", ".join(names) or "none" if ok else f"find failed: {err}"
    log(f"resource create-lost {cls} {name} for={lease_id} since={since} candidates={json.dumps(found)}")
    say("pool", f"CREATE-LOST {cls} {name} for {lease_id}: its create began {since} and its process is gone "
                f"(a server restart?); the placeholder is removed"
                f"{' and the request gets a new create' if queued else ''}. Resources made since then, not in the pool: "
                f"{found}. Check each, then resource add {cls} --name <name>, or delete it.", coordinator)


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
    heads, expired, pr_down, asked = {}, set(), False, set()
    last_expiry = 0.0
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
            if rec.get("from") != me and rec.get("to") in (None, me) and not VOTE_REQUEST.match(str(rec.get("message"))):
                print(f"INBOX {rec.get('from')}: {rec.get('message')}", flush=True)
            continue
        if path == PRS_EVENTS:
            if line.split(" ", 2)[1:2] and line.split(" ", 2)[1] in mine():
                print(line, flush=True)
            continue
        now_heads = own_heads(me)
        for c, q in now_heads.items():
            if (heads.get(c) or {}).get("id") != q["id"]:
                prio = f" priority {q['priority']}" if q.get("priority") else ""
                print(f"HEAD {c} {q['id']}{prio} — {q['holder'][:60]}: acquire it when the host and budget allow", flush=True)
        heads = now_heads
        for v in (read_json(VOTES) or {}).get("votes", []):
            if v["status"] == "open" and me not in v["votes"] and v["id"] not in asked:
                asked.add(v["id"])
                print(f"VOTE-REQUEST {v['id']} by {v['by']}: {v['text']}" + (f" · change {vote_change(v)}" if v.get("change") else "")
                      + f" — vote agree --id {v['id']} or vote object --id {v['id']} --text \"<why>\"", flush=True)
        prs = read_json(PRS_STATE) or {}
        down = time.time() - prs.get("at", 0) > 3 * (prs.get("pollS") or PRS_POLL_S) + 60
        if down != pr_down:
            pr_down = down
            print("PR-WATCHER down: no PR poll for a while; restart the server with `python3 -I <skill>/scripts/coordinator.py install`"
                  if down else "PR-WATCHER up", flush=True)
        if time.time() - last_expiry >= 60:
            renew_heartbeat(me)
            last_expiry, t, state = time.time(), now(), load()
            for c in class_names():
                for h in state[c]:
                    key = (c, h["id"], h["expiresAt"])  # an extended lease can expire again
                    if h["coordinator"] == me and key not in expired and dt.datetime.fromisoformat(h["expiresAt"]) < t:
                        expired.add(key)
                        left = len(drain(h["worktree"])) if h.get("worktree") else "?"
                        print(f'EXPIRED {c} {h["id"]} at {h["expiresAt"][11:16]}Z left={left} holder={h["holder"][:60]}', flush=True)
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
    print(restart_server(here))
    return code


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
    st = sub.add_parser("status")
    st.add_argument("--brief", action="store_true")
    dc = sub.add_parser("decision")
    dsub = dc.add_subparsers(dest="dcmd", required=True)
    da = dsub.add_parser("add")
    da.set_defaults(_self=("by",))
    da.add_argument("--text", required=True)
    da.add_argument("--task")
    da.add_argument("--href")
    da.add_argument("--option", action="append", help="a suggested answer; repeat for each (at most 4)")
    da.add_argument("--scope", choices=(MACHINE,), help="machine: one question for every coordinator, answered once")
    dn = dsub.add_parser("answer")
    dn.set_defaults(_self=("by",))
    dn.add_argument("--id", required=True)
    dn.add_argument("--choice", type=int, required=True, help="the option number, from 1")
    dn.add_argument("--notify", action="store_true", help="tell the coordinator (sender: dashboard)")
    dl = dsub.add_parser("clear")
    dl.set_defaults(_self=("by",))
    dl.add_argument("--id", help="one decision, from decision list")
    dl.add_argument("--task", help="the decisions of a task; refused when it has several, unless --all")
    dl.add_argument("--all", action="store_true", help="every decision, or with --task every one of that task")
    dl.add_argument("--scope", choices=(MACHINE,), help="clear your machine-scope decisions")
    dli = dsub.add_parser("list")
    dli.set_defaults(_self=("by",))
    dli.add_argument("--scope", choices=(MACHINE,), help="your machine-scope decisions")
    dli.add_argument("--all", action="store_true", help="with --scope machine: every coordinator's")
    dli.add_argument("--json", action="store_true")
    sub.add_parser("capacity")
    a = sub.add_parser("acquire")
    a.add_argument("cls", metavar="CLASS")
    a.set_defaults(_self=("coordinator",))
    a.add_argument("--holder", required=True)
    a.add_argument("--id", required=True)
    a.add_argument("--worktree", required=True)
    a.add_argument("--minutes", type=int, required=True)
    a.add_argument("--gib", type=float, help="expected peak GiB; default: queue entry estimate, then class peak")
    a.add_argument("--cpus", type=float, help="expected peak cores; default: queue entry estimate, then class peak")
    a.add_argument("--accept-size", action="store_true", help="grant a request below the observed peak: the member's reason fits")
    a.add_argument("--commands", help="the exact granted commands; default: the queue entry's")
    a.add_argument("--measure", action="store_true", help="start measure-peak in the background for this lease")
    rs = sub.add_parser("resource", help="the resources of a pool class: list, add, mark, remove")
    rs.add_argument("rcmd", choices=("list", "add", "mark", "remove"))
    rs.add_argument("cls", metavar="CLASS")
    rs.set_defaults(_self=("by",))
    rs.add_argument("--name", help="the resource; not needed for list")
    rs.add_argument("--state", choices=("free", "stopped", "failed"), default="free", help="add: the state it starts in; mark: the new state")
    rs.add_argument("--info", help="add: a JSON object shown to the holder, for example the host to connect to")
    rs.add_argument("--delete", action="store_true", help="remove: run the class's delete command first")
    w = sub.add_parser("wait")
    w.add_argument("cls", metavar="CLASS")
    w.set_defaults(_self=("coordinator",))
    w.add_argument("--holder", help="required for a new entry; an existing entry keeps its holder text unless given")
    w.add_argument("--id", required=True)
    w.add_argument("--minutes", type=int)
    w.add_argument("--gib", type=float)
    w.add_argument("--cpus", type=float)
    w.add_argument("--commands", help="the exact commands the lease would cover")
    w.add_argument("--worktree", help="sets the project whose class peak applies")
    w.add_argument("--priority", type=int, help="higher goes first; default: the task's priority, else 0")
    w.add_argument("--front", action="store_true", help="re-queue at the head (only for a run aborted by the coordinator)")
    w.add_argument("--prefer", action="append", metavar="KEY=VALUE", help="pool class: take a resource whose info matches first; the create command gets MOP_PREFER_<KEY>")
    w.add_argument("--resource", help="pool class: grant exactly this resource, or exit 3; never another one, never a new one")
    w.add_argument("--min-free-gib", type=float, help="pool class: grant only a resource with at least this much free disk (cleaned and checked again when under)")
    for name in ("unwait", "up", "move"):
        u = sub.add_parser(name)
        u.add_argument("cls", metavar="CLASS")
        u.add_argument("--id", required=True)
        if name == "move":
            u.add_argument("--to", type=int, required=True, help="position among ready entries, from 1")
        u.add_argument("--notify", action="store_true", help="tell each affected coordinator (sender: dashboard)")
    pk = sub.add_parser("park")
    pk.set_defaults(_self=("coordinator",))
    pk.add_argument("--name", required=True)
    pk.add_argument("--until", help="deadline YYYY-MM-DD; after it the task returns to Needs you as Revisit")
    pk.add_argument("--notify", action="store_true", help="tell the coordinator (sender: dashboard)")
    upk = sub.add_parser("unpark")
    upk.set_defaults(_self=("coordinator",))
    upk.add_argument("--name", required=True)
    upk.add_argument("--notify", action="store_true", help="tell the coordinator (sender: dashboard)")
    dm = sub.add_parser("dismiss")
    dm.set_defaults(_self=("coordinator",))
    dm.add_argument("--name", required=True, help="the task ID")
    dm.add_argument("--notify", action="store_true", help="tell the coordinator (sender: dashboard)")
    x = sub.add_parser("extend")
    x.add_argument("cls", metavar="CLASS")
    x.add_argument("--id", required=True)
    x.add_argument("--minutes", type=int, required=True)
    for name in ("hold", "ready"):
        h = sub.add_parser(name)
        h.add_argument("cls", metavar="CLASS")
        h.add_argument("--id", required=True)
        if name == "hold":
            h.add_argument("--reason", help="shown to the member as HELD <reason>")
            h.add_argument("--review", action="store_true",
                           help="keep the queue place but never auto-acquire this entry; only you grant it")
    dn = sub.add_parser("deny")
    dn.add_argument("cls", metavar="CLASS")
    dn.add_argument("--id", required=True)
    dn.set_defaults(_self=("by",))
    dn.add_argument("--reason", required=True, help="shown to the member as DENIED <reason>")
    adm = sub.add_parser("admission")
    asub = adm.add_subparsers(dest="acmd", required=True)
    ah = asub.add_parser("hold")
    ah.add_argument("cls", metavar="CLASS")
    ah.set_defaults(_self=("by",))
    ah.add_argument("--reason", required=True)
    acl = asub.add_parser("clear")
    acl.add_argument("cls", metavar="CLASS")
    acl.set_defaults(_self=("by",))
    acl.add_argument("--reason", help="for example what was cleaned up")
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
    se = sub.add_parser("sessions", help="compare your members with the app's live sessions: stale ids, idle members with unfinished work, untracked sessions")
    se.set_defaults(_self=("coordinator",))
    se.add_argument("--send", action="store_true", help="send each IDLE-WITH-WORK member its resume message")
    iv = sub.add_parser("idle", help="reply to a long-running member's IDLE: accept (checks the idle rules, then status idle) or --reject")
    iv.set_defaults(_self=("coordinator",))
    iv.add_argument("--name", required=True)
    iv.add_argument("--wake", help="accept: what wakes the member, from its IDLE line")
    iv.add_argument("--reject", action="store_true", help="keep the member active; --reason says what is left")
    iv.add_argument("--reason")
    lv = sub.add_parser("leave", help="reply to a member's LEAVE: accept (checks the done rules, then member remove) or --reject")
    lv.set_defaults(_self=("coordinator",))
    lv.add_argument("--name", required=True)
    lv.add_argument("--reject", action="store_true", help="keep the member; --reason says what is left")
    lv.add_argument("--reason")
    lv.add_argument("--validated", help="accept: the production check that passed, e.g. 'error rate flat 30 min'")
    lv.add_argument("--end-role", metavar="QUOTE", help="accept a standing member's LEAVE with the user's words ending its role")
    lv.add_argument("--no-release-check", action="store_true", help="accept: skip the release ancestry check (docs, CI-only)")
    lv.add_argument("--closed-by-user", nargs="+", action="extend", metavar="PR",
                    help="accept: these PRs may be CLOSED unmerged, by the user's decision (needs --quote)")
    lv.add_argument("--quote", help="the user's words that decided to close the --closed-by-user PRs")
    gr = sub.add_parser("grant", help="acquire a queued request from its id; the rest comes from the request")
    gr.set_defaults(_self=("coordinator",))
    gr.add_argument("--id", required=True)
    gr.add_argument("--accept-size", action="store_true", help="as acquire --accept-size, after a LEASE SIZE reason")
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
    rd = sub.add_parser("round", help="one call per heartbeat round: heartbeat, leases, silent members, inbox, votes, PRs, release")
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
    destination.add_argument("--session", help="dashboard session link returned by the member's host")
    destination.add_argument("--local", help="the Claude desktop session id (local_...) for the dashboard link")
    jn.add_argument("--repo", help="owner/repo for PR links; default: the worktree's GitHub origin")
    jn.add_argument("--project-root", help="for the project rules and lease sizes; default: the member's worktree")
    jn.add_argument("--dry-run", action="store_true", help="print the parsed fields and the member add, change nothing")
    wl = sub.add_parser("welcome", help="print the WELCOME text for a member")
    wl.set_defaults(_self=("coordinator",))
    wl.add_argument("--name", required=True)
    wl.add_argument("--project-root", help="for the project rules and lease sizes; default: the member's worktree")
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
    cm.add_argument("--reserve-gib", type=float)
    cm.add_argument("--reserve-cpus", type=float, help="cores kept free of leases")
    cm.add_argument("--size-margin", type=float, help="fraction a request may be below the observed peak (0.25 = 25%%)")
    cm.add_argument("--disk-floor-gib", type=float, help="below this many GiB free, no lease is granted")
    cm.add_argument("--disk-alarm-gib", type=float, help="below this many GiB free, the host check raises the disk alarm")
    cm.add_argument("--max-swapouts", type=int)
    cm.add_argument("--swap-interval-s", type=int)
    cm.add_argument("--load-per-core", type=float)
    cm.add_argument("--dashboard-port", type=int)
    cm.add_argument("--max-slots", action="append", help="CLASS=N hard cap; N=0 removes it")
    cpj = csub.add_parser("set-project")
    cpj.set_defaults(_self=("by",))
    cpj.add_argument("--reason", help="why, for example the user's words")
    cpj.add_argument("--root", required=True)
    cpj.add_argument("--name")
    cpj.add_argument("--base-branch")
    cpj.add_argument("--merge-method", choices=("merge", "squash", "rebase", "auto"),
                     help="auto: run gh pr merge --auto with no method flag (merge queue or repository default)")
    cpj.add_argument("--leases-default", choices=("on", "off"))
    cpj.add_argument("--class", dest="pcls", metavar="CLASS")
    cpj.add_argument("--max-minutes", type=int)
    cpj.add_argument("--minutes", choices=("learn", "fixed"), help="learn: suggest a request length from recorded run times; the limit stays --max-minutes")
    cpj.add_argument("--peak", choices=("learn", "fixed"))
    cpj.add_argument("--default-gib", type=float)
    cpj.add_argument("--default-cpus", type=float)
    sc = csub.add_parser("set-class")
    sc.set_defaults(_self=("by",))
    sc.add_argument("--reason", help="why, for example the user's words")
    sc.add_argument("name", metavar="CLASS")
    sc.add_argument("--description")
    sc.add_argument("--default-gib", type=float, help="expected peak; 0 = not memory-bound")
    sc.add_argument("--default-cpus", type=float, help="expected peak cores; 0 = not CPU-bound")
    sc.add_argument("--max-minutes", type=int)
    sc.add_argument("--reclaim-minutes", type=int, help="minutes after expiry before the server releases a lease (as fail) whose "
                    "worktree has no process left (default %d, pool classes 0; 0 = never)" % RECLAIM_MINUTES)
    sc.add_argument("--stall-minutes", type=int, help="minutes the head entry may wait for its own coordinator (undersized, "
                    "over the limit, review, incomplete or not on auto) before the auto grant passes over it (default %d; 0 = never)" % STALL_MINUTES)
    sc.add_argument("--settle", action="append", help="OTHER=SECONDS: after a grant of this class, OTHER waits (0 removes)")
    sc.add_argument("--pool-create", help="makes a class a pool of named resources: a shell command that creates one and prints "
                    'a JSON object {"name": ..., ...}; "" removes it')
    sc.add_argument("--pool-start", help="shell command that starts a stopped resource (reads MOP_RESOURCE); \"\" removes it")
    sc.add_argument("--pool-stop", help="shell command that stops a released resource; \"\" removes it")
    sc.add_argument("--pool-delete", help="shell command that deletes a resource (resource remove --delete); \"\" removes it")
    sc.add_argument("--pool-recycle", help="shell command that resets a resource to a clean state at each grant and release; "
                    'a failed reset destroys it with the delete command (references/leases.md); "" removes it')
    sc.add_argument("--pool-health", help="shell command run before every grant that prints a JSON line with freeGiB and memAvailGiB; "
                    'an unhealthy resource is marked failed, not granted, and the pool upkeep deletes it; "" removes it')
    sc.add_argument("--pool-clean", help="shell command run at each release before the health check that frees disk on the resource "
                    '(best effort, at most %d s; a failure goes on to the health check); "" removes it' % CLEAN_TIMEOUT)
    sc.add_argument("--pool-find", help="shell command that prints a JSON line {\"name\": ...} for each resource made since "
                    "MOP_SINCE; after a create dies (a server restart), the upkeep names them to the coordinator, and claims none; "
                    '"" removes it')
    sc.add_argument("--pool-min-free-gib", type=float, help=f"health: least free disk on / (default {HEALTH_MIN_FREE_GIB}); 0 = the default")
    sc.add_argument("--pool-min-mem-gib", type=float, help=f"health: least available memory (default {HEALTH_MIN_MEM_GIB}); 0 = the default")
    sc.add_argument("--pool-idle-delete-hours", type=float, help="the server's pool upkeep deletes an unheld resource idle this long (needs a delete command); 0 = never")
    sc.add_argument("--pool-stop-after-minutes", type=float, help="the server's pool upkeep runs the stop command on an unheld running resource idle this long; 0 = never stop")
    sc.add_argument("--pool-max", type=int, help="most resources the pool may hold; 0 = no cap")
    sc.add_argument("--pool-min", type=int, help="usable resources under which a delete after a failed restart sends POOL-LOW; 0 = never")
    sc.add_argument("--auto-acquire", choices=("on", "off"), help="on: the server grants this class's head entry when every gate passes")
    rc = csub.add_parser("remove-class")
    rc.set_defaults(_self=("by",))
    rc.add_argument("--reason", help="why, for example the user's words")
    rc.add_argument("name", metavar="CLASS")
    ck = csub.add_parser("project-key")
    ck.add_argument("path")
    vt = sub.add_parser("vote", help="a question every live coordinator votes on")
    vsub = vt.add_subparsers(dest="vcmd", required=True)
    vp = vsub.add_parser("propose")
    vp.set_defaults(_self=("by",))
    vp.add_argument("--text", required=True, help="the question and your facts, in one or two lines")
    vp.add_argument("--class", dest="cls", help="lease class defaults that apply when the vote passes")
    vp.add_argument("--project-root", help="with --class: one project's class; default: the machine class registry")
    vp.add_argument("--default-gib", type=float, help="with --class; 0 = no memory charge")
    vp.add_argument("--default-cpus", type=float, help="with --class; 0 = no core charge")
    vp.add_argument("--max-minutes", type=int, help="with --class; 0 = no limit")
    for name in ("agree", "object"):
        vv = vsub.add_parser(name)
        vv.set_defaults(_self=("by",))
        vv.add_argument("--id", required=True)
        vv.add_argument("--text", required=name == "object", help="your reason (required to object)")
    vl = vsub.add_parser("list", help="open votes, who has not agreed, and your vote; passes those that are due")
    vl.set_defaults(_self=("by",))
    vl.add_argument("--all", action="store_true", help="also passed and rejected votes")
    m = sub.add_parser("send", help="one message: to a coordinator, one of your members or scouts, or all live coordinators")
    m.set_defaults(_self=("sender",))
    m.add_argument("--to", required=True, help="a coordinator, one of your members or scouts, or all")
    m.add_argument("--text", required=True, help=f"plain sentences, at most {SEND_MAX} characters; details go in --file")
    m.add_argument("--file", help="a file with the details; its path is added to the message")
    m.add_argument("--direct", action="store_true", help="to a member: also try the session socket (best effort)")
    m.add_argument("--no-direct", action="store_true", help="to coordinators: the inbox record only")
    me = sub.add_parser("memory")
    mesub = me.add_subparsers(dest="mcmd", required=True)
    ru = sub.add_parser("rules", help="Markdown rulebooks (fleet, machine, project)")
    rusub = ru.add_subparsers(dest="rucmd", required=True)
    helpers = sub.add_parser("helper", help="manage on-demand resource routes").add_subparsers(dest="hcmd", required=True)
    roles = sub.add_parser("role", help="manage master and governor routes").add_subparsers(dest="rcmd", required=True)
    add_read_commands(sub, memory=mesub, helpers=helpers, roles=roles, rules=rusub)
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
    r_mig = rusub.add_parser("migrate", help="convert legacy memory/*.json into Markdown rulebooks")
    r_mig.set_defaults(_self=("by",))
    r_mig.add_argument("--project-root")
    r_mig.add_argument("--default-scope", choices=("fleet", "machine"), default="machine")
    r_mig.add_argument("--keep-json", action="store_true")
    r_mig.add_argument("--dry-run", action="store_true")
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
    export = mesub.add_parser("export")
    export.set_defaults(_self=("by",))
    export.add_argument("--scope", choices=("machine", "project", "all"))
    export.add_argument("--project-root")
    imp = mesub.add_parser("import")
    imp.set_defaults(_self=("by",))
    imp.add_argument("--file", help="received JSON file (default: stdin)")
    imp.add_argument("--project-root")
    ma = mesub.add_parser("add")
    ma.set_defaults(_self=("by",))
    ma.add_argument("--text", required=True)
    ma.add_argument("--kind", choices=("rule", "note"), default="rule")
    ma.add_argument("--project-root")
    ma.add_argument("--reason", help="why, for example the user's words")
    mu = mesub.add_parser("update")
    mu.set_defaults(_self=("by",))
    mu.add_argument("--id", required=True)
    mu.add_argument("--text", required=True, help="the full new text; the ID stays")
    mu.add_argument("--kind", choices=("rule", "note"))
    mu.add_argument("--project-root")
    mu.add_argument("--reason", help="why, for example the user's words")
    mr2 = mesub.add_parser("remove")
    mr2.set_defaults(_self=("by",))
    mr2.add_argument("--id", required=True)
    mr2.add_argument("--project-root")
    mr2.add_argument("--reason", help="why, for example the user's words")
    nt = sub.add_parser("note")
    nt.set_defaults(_self=("by",))
    nt.add_argument("--text", required=True)
    nt.add_argument("--pr", type=int)
    co = sub.add_parser("register")
    co.add_argument("name")
    co.add_argument("--focus", required=True)
    co.add_argument("--pr", type=int, nargs="+", action="extend", help="PR numbers, several allowed (--pr 1 2 or --pr 1 --pr 2)")
    co.add_argument("--general", action="store_true", help="general-purpose coordinator with no fixed scope")
    ho = sub.add_parser("handoff", help="open your name to another session's register for 2 minutes; the user confirms on the dashboard")
    ho.set_defaults(_self=("name",))
    hb = sub.add_parser("heartbeat")
    hb.set_defaults(_self=("name",))
    hb.add_argument("--focus")
    hb.add_argument("--pr", type=int, nargs="+", action="extend", help="PR numbers, several allowed (--pr 1 2 or --pr 1 --pr 2)")
    hb.add_argument("--status", choices=("active", "idle"))
    rs = sub.add_parser("resign")
    rs.set_defaults(_self=("name",))
    rs.add_argument("--to", help="hand the whole stack to this live coordinator: offer every member, give it every "
                    "stream, keep the PR claim for it; it runs adopt --from <me>")
    rs.add_argument("--note", help="with --to: the handoff note path")
    ad = sub.add_parser("adopt", help="take a coordinator's handed-over stack, or the members and streams of one that resigned")
    ad.set_defaults(_self=("coordinator",))
    ad.add_argument("--from", dest="source", required=True, help="the coordinator that resigned or offered")
    ls = sub.add_parser("leases")
    ls.add_argument("mode", choices=("on", "off"))
    ls.set_defaults(_self=("by",))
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
        prs.add_argument("--pr", type=int, nargs="+", action="extend", help="PR numbers, several allowed (--pr 1 2 or --pr 1 --pr 2); replaces the PR list")
        if name == "update":
            prs.add_argument("--clear-prs", dest="pr", action="store_const", const=[], help="clear the member's PR list after handing off its last PR")
        mx.add_argument("--repo", help="owner/repo for PR links; default: the worktree's GitHub origin")
        mx.add_argument("--status", choices=("pending", "active", "paused", "done"))
        mx.add_argument("--phase")
        mx.add_argument("--kind", choices=("ok", "work", "warn", "done"))
        mx.add_argument("--latest")
        mx.add_argument("--session", help="deep link for the dashboard; default: derived from --tool and --session-id")
        mx.add_argument("--stream", help='stream slug; "" clears it')
        mx.add_argument("--priority", type=int, help="task priority: 0 default, higher first, below 0 for background work")
        mx.add_argument("--parent", help="the JOIN parent field: a record only; every member answers to its coordinator")
        mx.add_argument("--role", choices=("puppet", "scout"), help="puppet (default) implements; scout watches and reports, read only")
        mx.add_argument("--target-class", choices=SCOUT_CLASSES, help="scout: what it watches (references/scouts.md)")
        mx.add_argument("--targets", help="scout: the targets, for example monitor ids, a release or PR numbers")
        mx.add_argument("--tick", type=float, help="scout: minutes between its checks; stale after 2 ticks with no tick")
        mx.add_argument("--end", help="scout: its end condition; omit for a long-running scout")
        mx.add_argument("--life", choices=MEMBER_LIVES, help="the JOIN's last field: ephemeral (LEAVE when done) or long-running (idle between tasks)")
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
    en.add_argument("--by", help="the member whose TASK REQUEST this answers, for the record; the task answers to you")
    en.add_argument("--task", required=True)
    en.add_argument("--name")
    en.add_argument("--pr", type=int, nargs="+", action="extend", help="PR numbers, several allowed (--pr 1 2 or --pr 1 --pr 2)")
    en.add_argument("--stream", help="stream slug (stream add)")
    en.add_argument("--priority", type=int, help="task priority: 0 default, higher first, below 0 for background work")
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
            sx.add_argument("--pr", type=int, nargs="+", action="extend", help="PR numbers, several allowed (--pr 1 2 or --pr 1 --pr 2); replaces the PR list")
        if name == "update":
            sx.add_argument("--owner", help="hand the stream to this live coordinator")
            sx.add_argument("--auto-acquire", choices=("on", "off"), help="on: the server grants lease requests of this stream's members")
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
    sub.add_parser("host-check")
    cw = sub.add_parser("calm-wait")
    cw.add_argument("--settle", type=int, default=0, help="seconds to wait first, e.g. while a stack starts")
    cw.add_argument("--retry", type=int, default=20)
    mp = sub.add_parser("measure-peak")
    mp.add_argument("--id", required=True)
    mp.add_argument("--worktree", required=True)
    mp.add_argument("--interval", type=float, default=15)
    dr = sub.add_parser("drain-check")
    dr.add_argument("--worktree", required=True)
    dr.add_argument("--port", type=int, action="append", help="also check for listeners on this port")
    dr.add_argument("--process", action="append", help="also count processes matching this pattern (pgrep -f)")
    wa = sub.add_parser("watch")
    wa.set_defaults(_self=("me",))
    wa.add_argument("--interval", type=int, default=180, help="seconds between hosted task polls")
    sub.add_parser("install").add_argument("--allow-rollback", action="store_true",
                                           help="install even when this copy is older than the installed commit")
    args, extra = p.parse_known_args(argv)
    adopt_thread_identity()  # before any identity lookup: a provider switch in a T3 Code thread keeps the name
    if getattr(args, "_self", None):
        me = caller()
        for attr in args._self:
            setattr(args, attr, me)
    if extra:
        left = identity_flags(extra, args, p)
        if left:
            p.error(f"unrecognized arguments: {' '.join(left)}")
    if args.cmd == "register":  # and once per round (round_cmd): not on every command
        version_warning()
    for attr in ("cls", "pcls"):
        name = getattr(args, attr, None)
        if name and name not in registry():
            p.error(f"unknown lease class {name}; known: {', '.join(class_names())} (add one with config set-class)")

    if (args.cmd in READS
            and (args.cmd != "memory" or args.mcmd == "list")
            and (args.cmd != "rules" or args.rucmd in ("list", "rev", "validate"))
            and (args.cmd != "helper" or args.hcmd == "list")
            and (args.cmd != "role" or args.rcmd == "list")):
        return read_cmd(args)
    if args.cmd == "rules":
        if args.rucmd in ("export", "import"):
            return rules_sync_cmd(args)
        if args.rucmd == "migrate":
            return rules_migrate_cmd(args)
        return rules_cmd(args)
    if args.cmd == "send":
        return send_cmd(args)
    if args.cmd == "note":
        note(args.by, args.text, args.pr)
        return 0
    if args.cmd == "memory":
        if args.mcmd in ("export", "import"):
            return sync_rules(args)
        return memory_cmd(args)
    unlocked = {"host-check": host_check_cmd, "calm-wait": calm_wait_cmd, "measure-peak": measure_peak_cmd,
                "drain-check": drain_check_cmd, "watch": watch_cmd, "install": install_cmd, "prs": prs_cmd,
                "pr": pr_cmd, "join": join_cmd, "welcome": welcome_cmd,
                "release": release_cmd, "round": round_cmd, "relay": relay_cmd, "waiver": relay_cmd}
    if args.cmd in unlocked:
        return unlocked[args.cmd](args)
    if args.cmd == "decision":
        return decision_cmd(args)
    if args.cmd in ("unwait", "up", "move"):
        return queue_edit_cmd(args)
    if args.cmd in ("park", "unpark"):
        return park_cmd(args)
    if args.cmd == "dismiss":
        return dismiss_cmd(args)
    if args.cmd == "acquire":
        return acquire_cmd(args)
    if args.cmd == "grant":
        return grant_cmd(args)
    if args.cmd == "leave":
        return leave_cmd(args)
    if args.cmd == "sessions":
        return sessions_cmd(args)
    if args.cmd == "idle":
        return idle_cmd(args)
    if args.cmd == "resource":
        if args.rcmd != "list" and not args.name:
            p.error("resource add|mark|remove needs --name")
        return resource_cmd(args)

    lock()
    try:
        if args.cmd in ("register", "handoff", "heartbeat", "resign", "leases", "member", "enroll", "stream", "adopt"):
            return roster_cmd(args)
        if args.cmd == "config":
            return config_cmd(args)
        if args.cmd == "vote":
            return vote_cmd(args)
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
        state = load()
        machine = load_machine()
        if args.cmd == "status":
            state["budget"] = budget(state, machine)
            if args.brief:
                print(brief(state))
                for line in role_lines(roster["roles"]):
                    print(line)
                for line in helper_lines(roster["helpers"]):
                    print(line)
            else:
                state["roles"] = roster["roles"]
                state["helpers"] = roster["helpers"]
                print(json.dumps(state, indent=1))
            return 0
        if args.cmd == "capacity":
            print(json.dumps(budget(state, machine), indent=1))
            return 0
        queue = state["queue"][args.cls]
        if args.cmd == "wait":
            try:
                prefer = parse_prefer(args.prefer)
            except ValueError as e:
                print(e)
                return 2
            if args.resource and not RESOURCE_NAME.match(args.resource):
                print(f"{args.resource} is not a valid resource name")
                return 2
            code, text = queue_entry(state, roster, args.cls, args.id, args.coordinator, args.holder, args.minutes,
                                     args.gib, args.cpus, args.commands, args.worktree, args.priority, args.front,
                                     changed_by=args.coordinator, prefer=prefer, resource=args.resource,
                                     min_free=args.min_free_gib)
            if code == 0:
                save(state, machine)
            print(text)
            return code
        if args.cmd == "extend":
            for h in state[args.cls]:
                if h["id"] == args.id:
                    code, text = extend_lease(h, args.cls, args.minutes)
                    if code:
                        print(text)
                        return code
                    save(state, machine)
                    log(f"extend {args.cls} {args.id} until {text}")
                    return 0
            print(f"{args.cls} not held by {args.id}")
            return 3
        if args.cmd == "admission":
            return admission_cmd(args, state, machine)
        if args.cmd in ("hold", "ready"):
            entry = next((q for q in queue if q["id"] == args.id), None)
            if not entry:
                print(f"{args.id} is not queued for {args.cls}")
                return 3
            for key in ("hold", "review", "reason"):
                entry.pop(key, None)
            if args.cmd == "hold":
                entry["review" if args.review else "hold"] = True
                if args.reason:
                    entry["reason"] = args.reason
            save(state, machine)
            log(f"{args.cmd}{' review' if args.cmd == 'hold' and args.review else ''} {args.cls} {args.id}"
                + (f" reason={json.dumps(args.reason)}" if args.cmd == 'hold' and args.reason else ""))
            return 0
        if args.cmd == "deny":
            if args.by not in roster["coordinators"]:
                print(f"{args.by} is not a registered coordinator")
                return 2
            entry = next((q for q in queue if q["id"] == args.id), None)
            if not entry:
                print(f"{args.id} is not queued for {args.cls}")
                return 3
            queue.remove(entry)
            denied = state.setdefault("denied", {})
            denied[args.id] = {"class": args.cls, "reason": args.reason, "by": args.by, "at": now().isoformat()}
            for old in sorted(denied, key=lambda k: denied[k]["at"])[:-50]:
                del denied[old]
            save(state, machine)
            log(f"deny {args.cls} {args.id} by={args.by} reason={json.dumps(args.reason)}")
            print(f"denied {args.id}")
            return 0
    finally:
        unlock()


def try_allowed(argv):
    """The read-only commands MOP_TRY=1 runs in this process from this copy, before an install: they write
    nothing, so they cannot race the server's lock."""
    cmd, rest = (argv[:1] or [""])[0], argv[1:]
    if cmd == "pr":
        return (rest[:1] or [""])[0] not in ("read", "auto")
    if cmd in ("decision", "relay", "waiver"):
        return "list" in rest[:1]
    return cmd in ("release", "welcome", "prs", "sizes", "who", "roster", "whoami", "inbox", "ledger", "events")


if __name__ == "__main__":
    if sys.argv[1:2] == ["install"]:
        sys.exit(main())  # install copies this skill copy's own files, so it runs here
    if os.environ.get("MOP_TRY") == "1":
        if not try_allowed(sys.argv[1:]):
            sys.exit("MOP_TRY=1 runs only read-only commands (pr, pr delta, release, welcome, decision|relay|waiver list, "
                     "and the shared-record reads); others need the installed helpers")
        sys.exit(main())  # try this copy's read-only commands before an install
    argv = sys.argv[1:]
    if argv[:2] == ["memory", "import"] and not any(
            a in ("--file", "-h", "--help") or a.startswith("--file=") for a in argv[2:]):
        # The server has no client stdin. Keep the payload off argv and out of the checkout.
        with tempfile.NamedTemporaryFile(prefix="mop-rules-") as f:
            shutil.copyfileobj(sys.stdin.buffer, f)
            f.flush()
            sys.exit(forward("coordinator", [*argv, "--file", f.name]))
    sys.exit(forward("coordinator", argv))
