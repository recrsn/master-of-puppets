# Remote coordinators

Each machine runs its own helper server and keeps its own roster, ledger and
lease queues. Puppets and scouts report to the coordinator on their machine.
Only coordinators message across machines. Find the peer's address and
authorized transport in your [host guide](hosts/README.md).

Each coordinator records agreed ownership, accepted handoffs and unresolved
delivery gaps with `coordinator.py note --text "..."` in its local ledger.
Identify the peer by machine and coordinator name. A local roster entry or
inbox write does not establish remote custody.

## Ownership

```text
COORDINATOR SYNC — <from> to <to> — <stream, repository/PR or scout target> — <owner> — <boundary or exception>
```

Send the initial split and then only changes that affect the shared work,
such as a PR merging, a stream changing hands or a watch losing coverage.
Name the repository with each
PR number. Distinguish the coordinator responsible for implementation from
one whose scout watches the same target. If two peers claim the same work,
settle the boundary with the other coordinator before assigning it locally.
Each heartbeat compares new peer messages and local changes against the
last shared revision, handoff or observation recorded in the ledger.
Catch up missed messages after an outage. If the host cannot replay them,
request changes since the last confirmed point. On heartbeat or reconnection,
also check for unresolved outbound messages, including ones recorded before
the last heartbeat. Retry a confirmed failed send if its contents still apply.
If delivery is uncertain, check the peer transcript or ask the peer before
resending. When the comparison finds
a discrepancy or an unresolved ownership or coverage question,
send `COORDINATOR SYNC? — <scope> — <what needs confirmation>` once and
record it locally. The peer replies with the owner or watch status it can
verify. Follow up when circumstances change or a missed handoff needs action.
Heartbeats, routine status, lease events and acknowledgments of acknowledgments
stay off the peer channel.

## Updating a peer installation

When coordinating an authorized update, send the tested commit SHA. Before
retrying an interrupted delivery, check whether a newer tested revision has
superseded it. Wait for the send result before writing its status in the
ledger. A failed send is pending delivery. An accepted send is awaiting
installation confirmation.

For a delayed request, read the installed `commit` from `source.json` and
compare it with the sender's SHA before changing the checkout. Fetch any
missing commits or history needed for the comparison. If the relationship
is still unknown, report both SHAs and wait for clarification. If the SHAs
differ and `git merge-base --is-ancestor "$requested_sha" "$installed_sha"`
succeeds, the recorded installation already includes the requested commit.
Skip the install and reply with the installed SHA and its last verification
result, or say that verification is unconfirmed. If the
checkout has since moved, include its HEAD and distinguish the earlier
verification from current live state. Wait for the sender to request that
newer SHA before installing it.

If the sender identifies an authorized history rewrite, verify the requested
SHA against the project's remote branch. When it matches, use a fresh clone
for validation and installation. Preserve unpublished local work and runtime
state. Merging the old branch back can restore the removed history. If the
remote tip differs, report both SHAs before changing the installation.

The receiver follows its own host's [lease configuration](leases.md) for
validation. With leases on, obtain a local BUILD grant before running tests.
With leases off, run authorized checks directly. Set `requested_sha` from
the sender's message, `skills_root` to the installed skills directory this
host uses, and `lease_id` to the held BUILD grant (empty with leases off).
Fetch the requested commit in the clean project checkout used for updates.
If that checkout has already advanced past the requested commit, report its
SHA so the sender can confirm which revision to install.

Set `checkout_root` to the project checkout's repository root. The `path`
in `source.json` records the installed scripts directory. If the host keeps
releases pinned by SHA, prepare a separate worktree at the requested commit
and use its root as `checkout_root`. Leave earlier releases at their recorded
commits. After tests pass, update the active role skills from the tested
checkout. `coordinator.py install` updates the live helpers separately. The
example below handles directory copies, links into the tested checkout, and
provider-specific skill directories that symlink into `skills_root` (for
example `~/.claude/skills` for Claude Code and `~/.gemini/config/skills` for
Antigravity; set `provider_skill_roots` to the space-separated list of those
directories on this host, or leave it empty). Passing those directories to
`verify_install.py` ensures newly added roles are symlinked for every active
provider, not only copied into `skills_root`.
If an active role links into a checkout that must advance, leave that
checkout at its current revision during validation. Prepare a detached
worktree at `requested_sha` and set `validation_root` to its absolute path.
Keep `checkout_root` pointed at the live checkout. Moving it earlier would
expose the new skill files even if a validator failed and the installer
never ran. For directory copies or a checkout already at the requested
revision, use the prepared target checkout for both roots.
For skills managed by a package manager or links into another release, replace
`refresh_roles` with the host's install or relink step for that exact checkout.
Run the following as a shell script with absolute paths for both roots.
Run requested skill validators with their dependencies in the validation
worktree before the full suite. Include any other required checks there.

```sh
scripts=skills/master-of-puppets/scripts
provider_skill_roots=${provider_skill_roots:-}
refresh_roles() {
  for role in master-of-puppets coordinator master governor helper puppet scout; do
    dest="$skills_root/$role"
    if ! [ "skills/$role" -ef "$dest" ]; then
      mkdir -p "$dest" && cp -R "skills/$role/." "$dest/" || return 1
    fi
    for root in $provider_skill_roots; do
      [ -d "$root" ] || continue
      link="$root/$role"
      if ! [ "$dest" -ef "$link" ]; then
        ln -sfn "$dest" "$link" || return 1
      fi
    done
  done
}
work_rc=0
test -n "${validation_root:-}" && cd "$validation_root" &&
  test -f "$scripts/coordinator.py" &&
  test -z "$(git status --porcelain)" &&
  test "$(git rev-parse HEAD)" = "$requested_sha" &&
  python3 -B -m unittest discover -s skills/master-of-puppets/tests &&
  test -n "${checkout_root:-}" && cd "$checkout_root" &&
  test -f "$scripts/coordinator.py" &&
  test -z "$(git status --porcelain)" &&
  git merge --ff-only "$requested_sha" &&
  test "$(git rev-parse HEAD)" = "$requested_sha" &&
  refresh_roles &&
  python3 -I "$scripts/coordinator.py" install &&
  python3 -I "$scripts/verify_install.py" "$requested_sha" "$skills_root" $provider_skill_roots || work_rc=$?

release_rc=0
if [ -n "$lease_id" ]; then
  result=fail
  if [ "$work_rc" -eq 0 ]; then result=pass; fi
  live_dir=${MACHINE_LEASE_DIR:-"$HOME/.local/state/machine-leases"}
  python3 -I "$live_dir/puppet.py" release BUILD --id "$lease_id" --result "$result" || release_rc=$?
fi
if [ "$work_rc" -ne 0 ]; then exit "$work_rc"; fi
exit "$release_rc"
```

The verifier checks the commit in `source.json`, every tracked file in the
installed skills, the three live helpers and the server's health response.
If it prints usage or fails, keep that result through diagnostics and lease
release. Reply once with the observed revision and verifier result. For each
requested validator, name the roles checked and the outcome, including any
roles skipped. If the peer asks about the coordinator or its watcher, report the latest heartbeat or
watcher connection you verified for that coordinator. Mark each requested
check you could not verify as unverified. Until the peer replies with its
installation result, report that installation as unconfirmed.

When the update requests notification of enrolled members, check the local
roster and send the change to each intended recipient, including idle owners.
Use each member's app route. Receiving new guidance leaves an idle assignment
idle until there is work.

## Handoff

1. When the user directs a handoff, or an authorized work request leads to
   one, send `HANDOFF — <from> to <to> — <scope> — <handoff note>`.
   For a handoff of all work, reconcile the outgoing owners’ tasks with their
   relevant worktrees, including work without a PR or stream todo. Check for
   uncommitted or untracked files and commits absent from the remote. Before
   assigning an old plan item as unstarted, check merged work for the behavior
   it already delivers, including changes shipped under a different PR title.
   List any outstanding or unverified requirements explicitly. Keep
   unpublished work on the sending machine and identify what still needs an
   authorized transfer until the receiver can access it.
   Include repository, pushed branches and heads, open PRs, remaining work,
   restrictions and completion criteria. For a stream todo, include the
   output of `coordinator.py stream todo show --name <stream> --id <n>` so
   the receiver has the requirements, subtasks and recorded PR verdict.
   For a scout, include its targets,
   last verified cursor, open alerts and gaps. Send the contents or an
   accessible artifact. A socket, local file path or worktree on the sending
   machine cannot serve as the transfer.
   For a private file, create an owner-only temporary directory on each host
   before writing or copying the file there. Verify the received checksum
   before reporting delivery. If the requested route is unavailable and the
   requester asked for a fallback proposal, report the blocker and proposed
   route. Use the alternative once authorized for that file and destination.
2. The receiver verifies the scope and sends
   `CUSTODY ACCEPTED — <receiver> owns <scope> — <local successor or pending>`.
   If it cannot take custody, it tells the sender why. Until acceptance,
   the sender keeps responsibility for outstanding work and reports any
   coverage gap. An accepted message in a transport queue is not acceptance
   of the work.
3. The receiver enrolls its own local owner or scout. The sender retires its
   local assignment and records the accepted boundary. For a watch, record
   when the old watch stopped and the new watch actually began. Existing
   gaps stay open until verified. Before interrupting a local owner, check
   its held and queued leases. Have it withdraw obsolete requests and
   release grants once its commands drain. If the owner is already offline,
   record the lease as outstanding local cleanup and follow the local
   [expiry procedure](leases.md).
   The successor obtains any needed lease on its own machine.
4. Once custody has moved and both sides can account for outstanding work,
   the receiver sends
   `HANDOFF CLOSED — <scope> — <result and evidence> — <cleanup done or still owed>`.
   Both peers record the result. Match retries to the original scope and
   handoff note before enrolling another owner or closing another assignment.

Leases apply to one physical machine. When both machines can reach the same
external resource, the coordinators agree separately which machine will use
it. A local grant cannot reserve that resource across machines.

## Scout findings

```text
ALERT FORWARD — <stream or target> — <P0|P1|P2> — <fingerprint> — <observation time, evidence and action needed>
```

The scout reports locally. Its coordinator forwards an actionable finding
to the peer that owns the affected work and preserves the severity and
fingerprint across updates. The owning coordinator routes it to its local
member. Apply the existing P0 escalation immediately, including while peer
delivery is pending. See [Scout routing and response](scouts.md).

## Rules

```text
RULES SYNC — <from> to <to> — <scope and repository if applicable> — <exported rules payload>
```

On an edit that applies to a peer, review the exported scope and send its
JSON through the authorized route. If an export also contains rules private
to this machine, share only the entries intended for the peer. Keep private
rules in helper state, outside Git.

| Rules to share | Sender runs |
| --- | --- |
| Machine rules, including the shared PR rules file if present | `coordinator.py memory export --scope machine` |
| One project's rules | `coordinator.py memory export --scope project --project-root <local-checkout>` |
| Machine rules and that project's rules | `coordinator.py memory export --scope all --project-root <local-checkout>` |

Only memory entries of kind `rule` travel. Each machine uses its own path to
the same repository. The receiver runs `coordinator.py memory import`, passing
the payload on stdin or with `--file <received-file>`. For a payload with
project rules, add `--project-root <receiver-checkout>`.

The import merges each rule by ID and `updatedAt` within its scope. It
compares the shared `pr-rules.md` as one document by modification time.
Newer changes win and ties keep the local version, so a retry leaves the
same result. Missing entries do not delete local rules. Communicate an
intended removal explicitly to the affected coordinator. Local capacity,
admission settings and credentials stay on their own machine.
