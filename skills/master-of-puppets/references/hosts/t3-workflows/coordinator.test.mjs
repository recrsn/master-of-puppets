import { test } from "node:test";
import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { mkdtempSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import {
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
test("one check-in and one escalation, no false heartbeat from observations", () => {
  const { state, tick, send } = fixture();
  send("update", { waiting: true }, "second");
  send("blocker", {}, "helper");
  assert.deepEqual(tick(29), []);
  assert.deepEqual(
    tick(30).map((x) => x.thread),
    ["a"],
  );
  assert.deepEqual(tick(40), []);
  assert.deepEqual(
    tick(60).map((x) => x.thread),
    ["desk"],
  );
  assert.deepEqual(tick(90), []);
  assert.equal(state.members.first.at, 1);
});
test("scout routes to owner, escalates urgent and respects parked routes", () => {
  const { send, rules } = fixture();
  const alert = (priority) =>
    send("alert", { priority, topic: "ui" }, "observer").out.map((x) => x.thread);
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
