import { test } from "node:test";
import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { mkdtempSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import {
  userRequest,
  plan,
  observe,
  cancelReview,
  finishReview,
  batch,
  resolve,
  validate,
  cleanCheckout,
} from "./mop/coordinator.mjs";

const sha = "a".repeat(40),
  other = "b".repeat(40);
function fixture() {
  const config = {
    space: "demo",
    master: "desk",
    members: {
      first: { thread: "a", role: "owner", stream: "fix", worktree: "/example" },
      second: { thread: "b", role: "owner", stream: "ui", worktree: "/example2" },
      observer: { thread: "c", role: "scout", stream: "fix" },
      helper: { thread: "d", role: "temporary", stream: "fix" },
    },
    tasks: {
      one: {
        owner: "first",
        pr: "https://example.com/one",
        project: "example",
        base: "main",
        ships: true,
        requirements: "fix",
      },
      two: {
        owner: "second",
        pr: "https://example.com/two",
        project: "example",
        base: "main",
        ships: false,
        requirements: "test",
        after: "one",
      },
      doc: { owner: "helper", requirements: "report" },
    },
  };
  const rules = {
    revision: "r1",
    routes: { ui: "second" },
    parked: [],
    staleMinutes: 30,
    batchSeconds: 60,
    reviewers: 2,
  };
  const state = { members: {}, tasks: {} };
  function event(kind, extra = {}, member = "first") {
    return {
      id: "request",
      kind,
      member,
      thread: config.members[member].thread,
      note: "evidence",
      ...extra,
    };
  }
  const send = (kind, extra, member) => plan(config, rules, state, event(kind, extra, member), 1);
  for (const member of Object.keys(config.members)) send("join", {}, member);
  const tick = (minutes) =>
    plan(config, rules, state, { kind: "heartbeat" }, minutes * 60000 + 1).out;
  return { config, rules, state, event, send, tick };
}

test("reject changed routes, owner mismatches, parked work and cycles", () => {
  const { send, config, rules } = fixture();
  assert.throws(() => send("update", { thread: "b" }), /Route/);
  assert.throws(() => send("update", { task: "two" }), /owner/);
  rules.parked.push("first");
  assert.throws(() => send("update"), /parked/);
  config.tasks.one.after = "two";
  assert.throws(() => validate(config, rules), /cycle/);
});
test("one check-in and a silent audit flag, no false heartbeat from observations", () => {
  const { state, tick, send } = fixture();
  send("update", { waiting: true }, "second");
  send("blocker", {}, "helper");
  assert.deepEqual(tick(29), []);
  assert.deepEqual(
    tick(30).map((x) => x.thread),
    ["a"],
  );
  assert.deepEqual(tick(40), []);
  assert.deepEqual(tick(60), []);
  assert.equal(state.members.first.escalated, true);
  assert.deepEqual(tick(90), []);
  assert.equal(state.members.first.at, 1);
});
test("scout routes to owner, escalates urgent and respects parked routes", () => {
  const { send, rules } = fixture();
  const alert = (priority) =>
    send("alert", { priority, topic: "ui" }, "observer").out.map((x) => x.thread);
  assert.deepEqual(alert("P1"), ["b"]);
  assert.deepEqual(alert("P2"), ["b"]);
  assert.deepEqual(alert("P0"), ["b", "desk"]);
  rules.parked.push("second");
  assert.deepEqual(alert("P1"), ["desk"]);
  assert.throws(() => send("alert", { priority: "P2", topic: "ui" }));
});
test("head/base/draft and merge commit are checked independently", () => {
  const { config } = fixture();
  const t = config.tasks.one;
  const pr = { state: "open", url: t.pr, baseBranch: "main", isDraft: true, headSha: sha };
  observe(t, { kind: "verify", sha }, pr);
  for (const invalid of [
    { baseBranch: "other" },
    { headSha: other },
    { isDraft: false },
    { url: "other" },
  ])
    assert.throws(() => observe(t, { kind: "verify", sha }, { ...pr, ...invalid }));
  assert.throws(() => observe(t, { kind: "merge", sha }, pr));
  observe(t, { kind: "merge", sha: other }, { ...pr, state: "merged", mergeCommitSha: other });
});
test("verification rejects duplicates, superseded heads and policy changes", () => {
  const { state, event, send } = fixture();
  const old = { task: "one", sha };
  assert.ok(send("verify", old).review);
  assert.equal(send("verify", old).status, "duplicate");
  const fresh = { ...old, id: "next", sha: other };
  send("verify", fresh);
  const pass = { pass: true, reason: "ok" };
  assert.equal(finishReview(state, event("verify", old), pass, true), null);
  assert.match(finishReview(state, event("verify", fresh), pass, false).text, /stale/);
  assert.equal(state.tasks.one.review.status, "stale");
});
test("merge advances only dependencies, deploy waits for matching scope and confirmed receipts", () => {
  const { config, rules, state, send, event } = fixture();
  const p = { task: "one", sha };
  assert.throws(() => send("verify", { task: "two", sha }, "second"), /parent/);
  assert.throws(() => send("deploy", p));
  assert.ok(send("merge", p).out.some((m) => m.thread === "b"));
  assert.throws(() => send("deploy", { ...p, sha: other }));
  assert.ok(send("deploy", p).batch);
  assert.equal(send("deploy", p).status, "duplicate");
  assert.deepEqual(batch(config, rules, state, 59000), []);
  assert.equal(batch(config, rules, state, 60001).length, 1);
  assert.deepEqual(batch(config, rules, state, 62000), []);
  assert.ok(send("receipt", p).confirm);
  assert.equal(send("idle", { clean: true }).status, "blocked");
  resolve(state, rules, event("receipt", p), null);
  assert.ok(send("receipt", p).confirm);
  resolve(state, rules, event("receipt", p), { choice: "confirmed", reason: "live" });
  assert.equal(send("idle", { clean: false }).status, "blocked");
  assert.match(send("idle", { clean: true }).out[0].text, /ACCEPTED/);
});
test("temporary agents must finish work before leaving", () => {
  const { send } = fixture();
  assert.throws(() => send("leave", { clean: true }));
  assert.equal(send("leave", { clean: true }, "helper").status, "blocked");
  send("done", { task: "doc" }, "helper");
  assert.match(send("leave", { clean: true }, "helper").out[0].text, /ACCEPTED/);
  assert.throws(() => send("update", {}, "helper"));
});
test("a decision timeout cannot grant authority", () => {
  const { send, event, state, rules } = fixture();
  assert.ok(send("decision").decision);
  assert.equal(resolve(state, rules, event("decision"), null).status, "held");
});
test("checkout with missing upstream, untracked files or local commits cannot go idle", async (t) => {
  const cwd = mkdtempSync(join(tmpdir(), "checkout-"));
  t.after(() => rmSync(cwd, { recursive: true, force: true }));
  const git = (...args) =>
    execFileSync(
      "git",
      [
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@example.com",
        "-c",
        "commit.gpgsign=false",
        ...args,
      ],
      { cwd, stdio: "ignore" },
    );
  git("init", "-b", "main");
  git("commit", "--allow-empty", "-m", "initial");
  assert.equal(await cleanCheckout(cwd), false);
  git("branch", "upstream");
  git("branch", "--set-upstream-to=upstream");
  assert.equal(await cleanCheckout(cwd), true);
  writeFileSync(join(cwd, "pending"), "example");
  assert.equal(await cleanCheckout(cwd), false);
  rmSync(join(cwd, "pending"));
  git("commit", "--allow-empty", "-m", "unpushed");
  assert.equal(await cleanCheckout(cwd), false);
});

test("new work is additive, changes to assigned scope require reconciliation", async () => {
  const { reconcile } = await import("./mop/coordinator.mjs");
  const { config, state } = fixture();
  reconcile(config, state);
  config.tasks.another = { owner: "second", requirements: "review" };
  reconcile(config, state);
  config.tasks.another.owner = "first";
  assert.throws(() => reconcile(config, state), /Reconcile/);
});
test("parked verification cannot pass and an old reply cannot overwrite another wait", () => {
  const { state, send, event } = fixture();
  const p = { task: "one", sha };
  send("verify", p);
  send("update", { waiting: true });
  finishReview(state, event("verify", p), { pass: true, reason: "ok" }, false);
  assert.equal(state.members.first.status, "waiting");
  assert.equal(state.tasks.one.review.status, "stale");
});

test("cancel releases only its own pending verification and permits same-head retry", () => {
  const { state, send, event } = fixture();
  const p = { task: "one", sha };
  send("verify", p);
  assert.equal(cancelReview(state, event("verify", p)), true);
  assert.equal(state.members.first.status, "active");
  assert.ok(send("verify", { ...p, id: "retry" }).review);
  assert.equal(cancelReview(state, event("verify", p)), false);
  assert.equal(state.tasks.one.review.status, "pending");
  assert.equal(state.members.first.status, "waiting");
});

test("review context reads a bounded range at the head, never the working file", async (t) => {
  const { sourceContext } = await import("./mop/coordinator.mjs");
  const cwd = mkdtempSync(join(tmpdir(), "review-"));
  t.after(() => rmSync(cwd, { recursive: true, force: true }));
  const git = (...args) => execFileSync("git", args, { cwd, encoding: "utf8" }).trim();
  git("init", "--quiet");
  writeFileSync(join(cwd, "settings"), "before\ntarget\nafter");
  writeFileSync(join(cwd, "helper"), "one\ntwo\nthree");
  git("add", "settings", "helper");
  git(
    "-c",
    "user.name=Test",
    "-c",
    "user.email=test@example.com",
    "-c",
    "commit.gpgsign=false",
    "commit",
    "-m",
    "settings",
  );
  const head = git("rev-parse", "HEAD");
  writeFileSync(join(cwd, "settings"), "new\nunrelated\ncontents");
  const range = { path: "settings", first: 2, last: 2 };
  assert.deepEqual((await sourceContext(cwd, head, range)).lines, ["target"]);
  const multi = await sourceContext(cwd, head, [range, { path: "helper", first: 1, last: 2 }]);
  assert.deepEqual(
    multi.excerpts.map((e) => [e.path, e.lines]),
    [
      ["settings", ["target"]],
      ["helper", ["one", "two"]],
    ],
  );
  for (const invalid of [{ path: "../settings" }, { first: 0 }, { last: 4 }, { last: 100 }]) {
    await assert.rejects(sourceContext(cwd, head, { ...range, ...invalid }), /context/);
  }
  await assert.rejects(sourceContext(cwd, head, []), /context/);
  await assert.rejects(sourceContext(cwd, head, Array(9).fill(range)), /context/);
  await assert.rejects(sourceContext(cwd, "HEAD", range), /context/);
});

test("governance cannot be a delivery target", () => {
  const { config, rules } = fixture();
  for (const governor of ["desk", "a", "c"])
    assert.throws(() => validate({ ...config, governor }, rules));
});
test("blockers stay in the audit record unless directed to an owner", () => {
  const { send, state } = fixture();
  assert.deepEqual(send("blocker").out, []);
  assert.equal(state.members.first.status, "blocked");
  assert.deepEqual(
    send("blocker", { topic: "ui" }).out.map((x) => x.thread),
    ["b"],
  );
  assert.throws(() => send("blocker", { topic: "unknown" }), /owner/);
});
test("linked decisions and batches use one local handoff and keep confirmation gates", () => {
  const { config, rules, send, state } = fixture();
  config.governor = "audit";
  config.masterEnvironment = "remote";
  const p = { task: "one", sha };
  const decision = send("decision");
  assert.ok(decision.decision);
  assert.ok(!send("merge", p).out.some((x) => x.thread === "desk"));
  send("deploy", p);
  const release = batch(config, rules, state, 60001);
  const receipt = send("receipt", p);
  assert.ok(receipt.confirm);
  for (const out of [decision.out, release, receipt.out]) {
    assert.equal(out.length, 1);
    assert.equal(out[0].thread, "a");
    assert.match(out[0].text, /master desk in environment remote/);
  }
});

function intake() {
  const f = fixture();
  const submit = (kind, fields = {}) =>
    userRequest(
      f.config,
      f.rules,
      f.state,
      {
        id: "request-1",
        kind,
        thread: ["ack", "complete"].includes(kind) ? "b" : "desk",
        note: "test evidence",
        ...(kind === "user_request" ? { topic: "ui", priority: "P2", owner: "second" } : {}),
        ...fields,
      },
      123,
      "run-" + kind,
    );
  return { ...f, submit };
}

test("requests fail closed without a matching live owner and a master sender", () => {
  const { submit, rules, state } = intake();
  for (const fields of [
    { topic: "unknown" },
    { task: "one" },
    { task: "unknown" },
    { owner: "first" },
    { thread: "c" },
    { thread: "a" },
    { id: "constructor" },
    { note: " " },
    { priority: "P3" },
  ])
    assert.throws(() => submit("user_request", fields));
  rules.parked.push("second");
  assert.throws(() => submit("user_request"), /unavailable/);
  rules.parked = [];
  for (const status of ["left", "blocked"]) {
    state.members.second.status = status;
    assert.throws(() => submit("user_request"));
  }
  delete state.members.second;
  assert.throws(() => submit("user_request"));
  assert.equal(state.requests, undefined);
});
test("one dispatch per request, pinned owner, priority sequence and gated completion", () => {
  const { submit, send, rules, state } = intake();
  state.tasks.two = { done: "independent work complete" };
  state.members.second.status = "idle";
  const sent = submit("user_request");
  assert.equal(sent.status, "assigned");
  assert.deepEqual(
    sent.out.map((m) => m.thread),
    ["b"],
  );
  assert.equal(state.members.second.status, "active");
  assert.deepEqual(submit("user_request").out, []);
  assert.throws(() => submit("user_request", { note: "different work" }), /bound/);
  assert.throws(() => submit("complete"), /Acknowledge/);
  assert.equal(send("idle", { clean: true }, "second").status, "blocked");
  rules.routes.ui = "first";
  rules.revision = "r2";
  assert.throws(() => submit("ack", { thread: "a" }));
  assert.throws(() => submit("priority", { thread: "b", priority: "P0", sequence: 1 }));
  const change = submit("priority", { sequence: 1, priority: "P1" });
  assert.equal(change.out[0].thread, "b");
  assert.equal(change.sequence, 2);
  assert.throws(() => submit("priority", { sequence: 1, priority: "P0" }));
  assert.deepEqual(submit("ack").out, []);
  assert.throws(() => submit("complete", { thread: "desk" }));
  assert.throws(() => submit("complete", { note: " " }));
  const done = submit("complete");
  assert.equal(done.out[0].thread, "desk");
  assert.equal(state.requests["request-1"].revision, "r1");
  assert.equal(state.requests["request-1"].evidence, "test evidence");
  assert.throws(() => submit("complete"));
  assert.throws(() => submit("priority", { sequence: 2, priority: "P0" }));
  assert.equal(send("idle", { clean: true }, "second").status, "recorded");
});
function linkedIntake() {
  const f = intake();
  f.config.linkedHosts = { build: { environmentId: "build-env", governor: "remote-audit" } };
  f.rules.linked = {
    build: {
      environmentId: "build-env",
      revision: "remote-v1",
      routes: { ui: "second" },
      parked: [],
      owners: { second: { thread: "remote-b", status: "idle", tasks: ["two"] } },
    },
  };
  const send = (kind, fields = {}) => f.submit(kind, { host: "build", thread: "desk", ...fields });
  const receipt = (kind, id, fields = {}) =>
    send(kind, {
      sender: "remote-b",
      environment: "build-env",
      messageId: id,
      sequence: 1,
      ...fields,
    });
  return { ...f, send, receipt };
}
test("linked packets stay pending until accepted, owner replies are scoped to the pinned route", () => {
  const { send, receipt, state, submit } = linkedIntake();
  const r = send("user_request", { task: "two" });
  assert.deepEqual(r.out, []);
  assert.equal(r.packet.environmentId, "build-env");
  assert.equal(r.packet.threadId, "remote-b");
  assert.equal(r.packet.mode, "queue");
  assert.equal(r.packet.clientRequestId, state.requests["request-1"].pending.clientRequestId);
  assert.equal(send("user_request", { task: "two" }).status, "duplicate");
  assert.throws(() => submit("user_request", { task: "two" }), /host/);
  assert.throws(() => receipt("ack", "in"), /delivery/);
  assert.throws(() => receipt("delivered", "out", { sequence: 2 }));
  assert.throws(() => receipt("delivered", "out", { sender: "other" }));
  receipt("delivered", "out");
  assert.throws(() => receipt("ack", "out"));
  assert.throws(() => receipt("ack", "in", { environment: "wrong" }));
  assert.throws(() => receipt("ack", "in", { thread: "remote-b" }));
  assert.equal(receipt("ack", "in").status, "acknowledged");
  const update = send("priority", { sequence: 1, priority: "P1" });
  assert.equal(update.packet.threadId, "remote-b");
  assert.deepEqual(update.out, []);
  receipt("delivered", "out2", { sequence: 2 });
  assert.throws(() => receipt("complete", "in"));
  assert.deepEqual(receipt("complete", "end").out, []);
  assert.equal(state.requests["request-1"].status, "completed");
  assert.equal(state.requests["request-1"].pending, undefined);
});
test("linked assignment rejects unknown environments, held owners, conflicting tasks and governance", () => {
  const { config, rules, send } = linkedIntake();
  assert.throws(() => send("user_request", { host: "other" }));
  assert.throws(() => send("user_request", { task: "one" }));
  const c = rules.linked.build;
  c.parked = ["second"];
  assert.throws(() => send("user_request"));
  c.parked = [];
  c.owners.second.thread = "remote-audit";
  assert.throws(() => send("user_request"));
  c.owners.second.thread = "remote-b";
  config.linkedHosts.build.environmentId = "different";
  assert.throws(() => send("user_request"));
});
