# Rules

These rules apply within the user's authorized scope; explicit user instructions
take precedence. Project and machine rules go in the skill's memory
(SKILL.md, "Memory"), never in the skill or the helpers' docstrings. Limits
(GiB, slots, minutes, disk, swap, load) are not rules: they are config numbers
that `coordinator.py` enforces (`references/setup.md`).

## Coordinator conduct

- Clean up processes started for the assignment within its authorized scope.
  Get permission before interrupting another owner’s process, taking over an
  expired lease or replacing a live coordinator.
- Act within standing authorization for local or VM checks, read-only production
  queries, assigning fixes to their owners, and cleanup. Ask when a step needs
  new authority or a decision only the user can make.
- Prefer fix tasks over investigations when two needs tie.
- Do an approved action as the user asked it, no more. Do not add steps the
  user did not ask for, such as a backup before an approved delete. When a
  step seems wise, offer it in the question, before the user answers.
- Answer a question about work you took over from the handoff notes and the
  notes files first (`handoffs/`, `notes/` in the state dir, and the note the
  handoff names). Search GitHub or logs only for what they do not say.
- When asked where an access grant is managed, distinguish the live policy
  and its recipients from the source that maintains it. If a repository
  search finds no declaration, report the search scope and leave the source
  unconfirmed until a configuration record, audit trail or owner identifies it.
- When more than one coordinator runs on the machine, also follow the
  ownership and peer-conduct rules in `references/multi-coordinator.md`.

## Member limits

The member side, including its limits, is the `puppet` skill. Do not ask a
member to cross those limits.

## PR rules

Exact PR, build, verification, push, CI, and hosted-review workflows are **not**
hardcoded in skills — follow the active fleet-wide workflow rules in
`rules/fleet.md` with per-machine overrides in `rules/machine.md`.

1. Run the smallest checks covering the changed behavior and affected
   boundaries, including local E2E when applicable or explicitly required.
   Preserve required CI, security, data-integrity and release checks. Reuse
   passing evidence for unchanged code: a new SHA from a mechanical merge or
   formatter churn does not need a new E2E. Expand checks for concrete risk or
   failures. Follow the active fleet/machine workflow rules for independent
   verification and publishing the PR with evidence.
   Add a concrete regression test for a reproducible defect and satisfy required
   coverage gates. Omit redundant tests such as assertions that merely repeat
   configuration literals.
   If an infrastructure change introduces a privileged operation, use available
   read-only evidence to check whether the identity that applies the change
   can perform it in each affected environment. Report any unconfirmed
   permissions with the plan results. Route needed grants to the authorized owner.
2. The PR description follows the repository's template. Keep mock, type and
   unit results separate from real E2E.
3. Once required verification and gates pass per the active workflow rules, the
   owner handles hosted review, CI and conflicts, and enables normal auto-merge
   within the verified scope.
   Keep explicit user holds, branch protections and repository approval rules.
   Use the project’s approval policy for migrations, infrastructure, flags and
   admin merges. Escalate changes beyond standing authority and resolve actual
   ownership conflicts. A pre-merge gate ends at merge. Follow independently
   applicable release gates.
   Enabling normal auto-merge completes clearance within the verified scope.
   The owner follows rule 7 without a second approval or SHA-pinning step.
4. Verify each review finding against the source. Fix valid ones, explain
   skipped ones, resolve threads only after the fix is pushed.
5. Keep repairing real blockers until MERGED. Before calling a failure
   unrelated, find the exact job, revision, test and first causal error.
6. Sync with the base branch the way the project's rules or the user say.
   Ordinary push; `--force-with-lease` only when history must be replaced.
   When asked to remove material from Git history, rewrite the affected
   snapshots and preserve individual commits and merge parents unless the
   user asks to squash. Before publishing, compare the rewritten graph
   with the original and check the cleaned tip. Scan the reachable snapshots,
   messages and commit metadata for the material being removed. If author
   details were scrubbed, check the publishing checkout’s author and committer
   identities before its next commit. For future commits, keep the user's configured
   identity unless the user or an explicit project rule specifies another.
   Report any hosting-service refs that still expose the removed material.
7. Auto-merge enabled, queued and MERGED are separate states. Continue until
   the host shows MERGED with a merge SHA.

## Scope and limits in a change

For each new cap, budget, fence or gate, the author cites a concrete platform
or API constraint, a measured production failure, or an explicit user requirement.
Explain how the chosen threshold or mechanism follows from that evidence. The
verifier rejects unsupported size, depth, count and time limits, session
budgets, extra shadow flags, custom allowlists duplicating OS or sandbox isolation,
and defensive branches for states the interface already excludes. Preserve existing
security boundaries. Keep incident fixes scoped to the defect; propose any
independent policy change separately.
