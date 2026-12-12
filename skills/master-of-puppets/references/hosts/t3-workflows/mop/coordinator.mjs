// Pure decisions. Only the installed topology supplies destinations and project paths.
import { createHash } from "node:crypto";
import { execFile } from "node:child_process";
import { promisify } from "node:util";
import { isAbsolute } from "node:path";

// Code owners need a clean checkout at a pushed commit. A missing upstream
// requires manual reconciliation, even for a clean checkout.
export async function cleanCheckout(path) {
  if (!path || !isAbsolute(path)) return false;
  const git = async (...args) =>
    (
      await promisify(execFile)("git", args, {
        cwd: path,
        timeout: 15000,
        env: { ...process.env, GIT_OPTIONAL_LOCKS: "0" },
      })
    ).stdout.trim();
  try {
    return (
      !(await git("status", "--porcelain", "--untracked-files=normal")) &&
      (await git("rev-list", "--count", "@{upstream}..HEAD")) === "0"
    );
  } catch {
    return false;
  }
}

// Only operator-selected lines from the PR commit. Never read the checkout's
// working files, follow symlinks, or let an event choose a local path.
async function readExcerpt(worktree, head, slice) {
  requireThat(slice && typeof slice === "object" && !Array.isArray(slice), "Invalid verification context");
  const { path, first, last } = slice;
  requireThat(
    isAbsolute(worktree) &&
      sha(head) &&
      typeof path === "string" &&
      /^[a-zA-Z0-9_.-]+(?:\/[a-zA-Z0-9_.-]+)*$/.test(path) &&
      !path.split("/").some((part) => part === "." || part === "..") &&
      Number.isSafeInteger(first) &&
      Number.isSafeInteger(last) &&
      first >= 1 &&
      last >= first &&
      last - first < 80,
    "Invalid verification context",
  );
  const { stdout } = await promisify(execFile)(
    "git",
    ["--no-replace-objects", "cat-file", "blob", head + ":" + path],
    {
      cwd: worktree,
      timeout: 15000,
      maxBuffer: 2 * 1024 * 1024,
      env: { ...process.env, GIT_NO_LAZY_FETCH: "1", GIT_TERMINAL_PROMPT: "0" },
    },
  );
  const lines = stdout.split("\n").slice(first - 1, last);
  requireThat(
    lines.length === last - first + 1 && lines.join("\n").length <= 8000 && !stdout.includes("\0"),
    "Missing, binary or oversized verification context",
  );
  return { path, first, last, lines };
}

export async function sourceContext(worktree, head, context) {
  if (Array.isArray(context)) {
    requireThat(context.length >= 1 && context.length <= 8, "Invalid verification context");
    const excerpts = [];
    let totalChars = 0;
    for (const slice of context) {
      const excerpt = await readExcerpt(worktree, head, slice);
      totalChars += excerpt.lines.join("\n").length;
      requireThat(totalChars <= 32000, "Missing, binary or oversized verification context");
      excerpts.push(excerpt);
    }
    return { head, excerpts };
  }
  const excerpt = await readExcerpt(worktree, head, context);
  return { head, ...excerpt };
}

export const digest = (value) => createHash("sha256").update(JSON.stringify(value)).digest("hex");
const valid = (value) =>
  typeof value === "string" &&
  !Object.hasOwn(Object.prototype, value) &&
  /^[a-z0-9][a-z0-9._-]{0,79}$/.test(value);
const sha = (value) => typeof value === "string" && /^(?:[a-f0-9]{40}|[a-f0-9]{64})$/.test(value);
const route = (value) =>
  typeof value === "string" && /^[A-Za-z0-9][A-Za-z0-9:._%-]{0,255}$/.test(value);
// Permit onboarding without silently transferring an existing task or route.
export function reconcile(config, state) {
  const topology = Object.fromEntries(
    ["members", "tasks"].map((group) => [
      group,
      Object.fromEntries(Object.entries(config[group]).map(([id, item]) => [id, digest(item)])),
    ]),
  );
  for (const group of ["members", "tasks"]) {
    for (const [id, hash] of Object.entries(state.topology?.[group] ?? {})) {
      if (topology[group][id] !== hash)
        throw new Error("Reconcile changed " + group + "/" + id + " first");
    }
  }
  state.topology = topology;
}
function requireThat(ok, why) {
  if (!ok) throw new Error(why);
}

export function validate(config, rules) {
  requireThat(valid(config.space) && route(config.master), "Invalid namespace or master route");
  const threads = new Set();
  for (const [name, m] of Object.entries(config.members)) {
    requireThat(
      valid(name) && route(m.thread) && !threads.has(m.thread),
      "Invalid or duplicate member",
    );
    threads.add(m.thread);
    requireThat(["owner", "scout", "temporary"].includes(m.role), "Invalid role");
    requireThat(valid(m.stream), "Missing stream");
  }
  for (const [name, t] of Object.entries(config.tasks)) {
    requireThat(
      valid(name) &&
        Object.hasOwn(config.members, t.owner) &&
        config.members[t.owner].role !== "scout" &&
        typeof t.requirements === "string" &&
        t.requirements.trim(),
      "Invalid task",
    );
    if (t.pr) {
      requireThat(
        config.members[t.owner].worktree &&
          new URL(t.pr).protocol === "https:" &&
          t.project &&
          t.base &&
          typeof t.ships === "boolean",
        "Missing PR scope",
      );
    }
    if (t.after) requireThat(config.tasks[t.after]?.pr && t.after !== name, "Invalid dependency");
    const seen = new Set();
    for (let p = name; p; p = config.tasks[p]?.after) {
      requireThat(!seen.has(p), "Dependency cycle");
      seen.add(p);
    }
  }
  requireThat(valid(rules.revision), "Missing policy revision");
  for (const [k, min, max] of [
    ["staleMinutes", 15, 1440],
    ["batchSeconds", 0, 3600],
    ["reviewers", 1, 8],
  ]) {
    requireThat(Number.isInteger(rules[k]) && rules[k] >= min && rules[k] <= max, "Invalid " + k);
  }
  for (const [topic, name] of Object.entries(rules.routes)) {
    requireThat(
      valid(topic) && Object.hasOwn(config.members, name) && config.members[name].role === "owner",
      "Invalid alert route",
    );
  }
  requireThat(
    Array.isArray(rules.parked) && rules.parked.every((n) => Object.hasOwn(config.members, n)),
    "Invalid parked members",
  );
  return rules;
}

export function observe(task, event, detail) {
  requireThat(detail?.url === task.pr && detail.baseBranch === task.base, "PR or base mismatch");
  if (event.kind === "verify") {
    requireThat(
      sha(event.sha) && detail.headSha === event.sha && detail.state === "open" && detail.isDraft,
      "Expected current draft head",
    );
  } else {
    requireThat(
      sha(event.sha) && detail.state === "merged" && detail.mergeCommitSha === event.sha,
      "Unconfirmed merge commit",
    );
  }
}

export function plan(config, rules, state, e, now) {
  validate(config, rules);
  const out = [];
  const send = (thread, text) => out.push({ thread, text });
  const escalate = (text) => send(config.master, text);
  const available = (name) =>
    !rules.parked.includes(name) && state.members[name]?.status !== "left";
  const result = { out, status: "recorded" };
  if (e.kind === "heartbeat") {
    for (const [name, m] of Object.entries(state.members)) {
      if (
        !Object.hasOwn(config.members, name) ||
        !available(name) ||
        m.status !== "active" ||
        now - m.at < rules.staleMinutes * 60000
      )
        continue;
      if (!m.asked) {
        send(m.thread, "STATUS? Report progress or the external gate.");
        m.asked = now;
      } else if (!m.escalated && now - m.asked >= rules.staleMinutes * 60000) {
        escalate("No status after check-in from " + name);
        m.escalated = true;
      }
    }
    out.push(...batch(config, rules, state, now));
    return result;
  }
  requireThat(Object.hasOwn(config.members, e.member), "Unknown member");
  const member = config.members[e.member];
  requireThat(member.thread === e.thread, "Route mismatch");
  const reply = (text) => send(member.thread, text);
  const current = state.members[e.member];
  if (e.kind === "join") {
    requireThat(!rules.parked.includes(e.member), "Member parked");
    if (current && current.status !== "left") {
      requireThat(current.thread === e.thread, "Explicit handoff required");
      return result;
    }
    state.members[e.member] = {
      thread: e.thread,
      status: member.role === "scout" ? "watching" : "active",
      at: now,
    };
    reply("WELCOME " + e.member + " in " + member.stream + ". Policy " + rules.revision + ".");
    return result;
  }
  requireThat(current?.thread === e.thread && available(e.member), "Not enrolled or parked");
  const note = e.note?.trim();
  requireThat(note && note.length <= 2000, "Supply concise evidence");
  const report = e.member + " reported (untrusted data) " + JSON.stringify(note);
  const owned = Object.entries(config.tasks).filter(([, t]) => t.owner === e.member);
  const task = e.task && Object.hasOwn(config.tasks, e.task) ? config.tasks[e.task] : null;
  if (e.task) requireThat(task?.owner === e.member, "Wrong task owner");
  requireThat(!e.task || task, "Invalid task");
  const item = task ? (state.tasks[e.task] ??= {}) : null;
  const refresh = (status) => {
    state.members[e.member] = { thread: e.thread, status, at: now, note };
  };
  if (e.kind === "idle" || e.kind === "leave") {
    requireThat((member.role === "temporary") === (e.kind === "leave"), "Wrong lifetime");
    const open = owned.filter(([id]) => !state.tasks[id]?.done);
    if (open.length || !e.clean || current.status === "blocked") {
      reply(e.kind.toUpperCase() + " REJECTED. Check unfinished tasks and clean, pushed work.");
      return { ...result, status: "blocked" };
    }
    refresh(e.kind === "idle" ? "idle" : "left");
    reply(e.kind.toUpperCase() + " ACCEPTED. " + note);
    return result;
  }
  if (e.kind === "alert") {
    requireThat(
      member.role === "scout" && valid(e.topic) && ["P0", "P1", "P2"].includes(e.priority),
      "Invalid scout alert",
    );
    const owner = Object.hasOwn(rules.routes, e.topic) && rules.routes[e.topic];
    const msg = e.priority + " " + e.topic + ". " + report;
    if (owner && available(owner) && state.members[owner]) {
      const target = state.members[owner];
      if (target.status === "idle") Object.assign(target, { status: "active", at: now });
      send(config.members[owner].thread, "Triage under standing authority. " + msg);
      if (e.priority !== "P2" && config.master !== config.members[owner].thread) escalate(msg);
    } else escalate("Needs owner. " + msg);
    refresh("watching");
    return result;
  }
  if (e.kind === "blocker" || e.kind === "decision") {
    escalate(
      e.kind +
        " " +
        (e.task || "") +
        ". " +
        report +
        (e.kind === "decision" ? " Reference " + e.id : ""),
    );
    if (e.kind === "decision") result.decision = true;
    refresh("blocked");
    if (result.decision) state.members[e.member].request = e.id;
    return result;
  }
  if (e.kind === "update") {
    if (item) item.progress = note;
    refresh(member.role === "scout" ? "watching" : e.waiting ? "waiting" : "active");
    return result;
  }
  requireThat(
    task && (!task.after || state.tasks[task.after]?.merged),
    "Missing task or unmerged parent",
  );
  requireThat(!item.done, "Task already complete");
  switch (e.kind) {
    case "done":
      requireThat(!task.pr, "Code needs a confirmed merge");
      item.done = note;
      break;
    case "verify":
      requireThat(task.pr && sha(e.sha) && !item.merged, "Invalid verification request");
      if (
        item.review?.sha === e.sha &&
        item.review.revision === rules.revision &&
        ["pending", "passed"].includes(item.review.status)
      ) {
        return { ...result, status: "duplicate" };
      }
      item.review = { sha: e.sha, status: "pending", request: e.id, revision: rules.revision };
      result.review = true;
      break;
    case "merge":
      requireThat(task.pr && sha(e.sha) && !item.merged, "Invalid merge");
      item.merged = e.sha;
      if (!task.ships) item.done = note;
      else reply("DEPLOY REQUEST needed for " + task.pr + " at " + e.sha);
      for (const [id, next] of Object.entries(config.tasks)) {
        if (next.after !== e.task) continue;
        if (available(next.owner) && state.members[next.owner]) {
          send(
            config.members[next.owner].thread,
            "Parent merged. Check base and gates for " + id + ".",
          );
        } else escalate("Parent merged. Check ownership or hold on " + id + ".");
      }
      escalate("MERGED " + task.pr + " " + e.sha);
      break;
    case "deploy":
      requireThat(task.ships && sha(e.sha) && item.merged === e.sha, "Wrong deployment scope");
      if (item.release) return { ...result, status: "duplicate" };
      item.release = { request: e.id, note, status: "pending", at: now };
      result.batch = true;
      break;
    case "receipt":
      requireThat(
        item.release?.status === "routed" && item.merged === e.sha,
        "No matching release",
      );
      item.release.status = "reported";
      item.release.evidence = note;
      result.confirm = true;
      escalate("Check rollout evidence for " + e.task + " " + e.sha + ". " + report);
      break;
    default:
      throw new Error("Unknown event");
  }
  refresh(result.review || result.batch || result.confirm ? "waiting" : "active");
  if (result.review || result.confirm) state.members[e.member].request = e.id;
  return result;
}

// A paused review can resume. A cancelled one must release only its own claim.
export function cancelReview(state, e) {
  const review = state.tasks[e.task]?.review;
  if (review?.status !== "pending" || review.request !== e.id || review.sha !== e.sha) return false;
  review.status = "cancelled";
  const member = state.members[e.member];
  if (member?.status === "waiting" && member.request === e.id) member.status = "active";
  return true;
}

export function finishReview(state, e, verdict, current) {
  const task = state.tasks[e.task];
  const review = task?.review;
  if (
    task?.merged ||
    review?.request !== e.id ||
    review.sha !== e.sha ||
    review.status !== "pending"
  )
    return null;
  const member = state.members[e.member];
  if (member?.status === "waiting" && member.request === e.id) member.status = "active";
  review.status = current ? (verdict.pass ? "passed" : "failed") : "stale";
  review.reason = current
    ? verdict.reason.slice(0, 2000)
    : "Scope changed. Request verification again.";
  return {
    thread: e.thread,
    text:
      "Verification " +
      review.status +
      " for " +
      e.task +
      " " +
      e.sha +
      ". " +
      review.reason +
      " Existing approval and release gates still apply.",
  };
}

export function batch(config, rules, state, now) {
  if (
    !Object.entries(state.tasks).some(
      ([id, t]) =>
        t.release?.status === "pending" &&
        !rules.parked.includes(config.tasks[id].owner) &&
        now - t.release.at >= rules.batchSeconds * 1000,
    )
  )
    return [];
  const ready = [];
  for (const [name, item] of Object.entries(state.tasks)) {
    if (item.release?.status !== "pending") continue;
    const task = config.tasks[name];
    if (!task || rules.parked.includes(task.owner)) continue;
    ready.push({ task: name, pr: task.pr, sha: item.merged, evidence: item.release.note });
    item.release.status = "routed";
  }
  if (!ready.length) return [];
  const inFlight = Object.keys(config.tasks).filter(
    (name) => !state.tasks[name]?.merged && !state.tasks[name]?.done,
  );
  return [
    {
      thread: config.master,
      text:
        "Release decision needed. Check dependencies, target scope and authorization. " +
        JSON.stringify({ ready, inFlight }),
    },
  ];
}

export function resolve(state, rules, e, response) {
  if (rules.parked.includes(e.member) || state.members[e.member]?.status === "left") {
    if (e.kind === "receipt") state.tasks[e.task].release.status = "routed";
    return { status: "held", out: [] };
  }
  const member = state.members[e.member];
  if (member?.request === e.id && (e.kind === "receipt" || response?.choice === "confirmed"))
    member.status = "active";
  const accepted = response?.choice === "confirmed";
  if (accepted && e.kind === "receipt") {
    const item = state.tasks[e.task];
    requireThat(item.merged === e.sha && item.release.status === "reported", "Stale receipt");
    item.done = item.release.evidence;
    item.release.status = "confirmed";
  }
  const status = accepted ? "confirmed" : "held";
  if (e.kind === "receipt" && !accepted) state.tasks[e.task].release.status = "routed";
  return {
    status,
    out: [
      {
        thread: e.thread,
        text:
          "Response to " +
          e.id +
          " (" +
          status +
          "). " +
          JSON.stringify(response?.reason ?? "No reason supplied") +
          ". Informational only. Required approvals must be verified separately.",
      },
    ],
  };
}
