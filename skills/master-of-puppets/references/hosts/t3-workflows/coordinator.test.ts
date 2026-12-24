import { test } from "node:test";
import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { readFileSync } from "node:fs";
import {
  buildAdvisorLearningMessage,
  buildDecisionPrompt,
  buildLaunchNotification,
  buildVectorAlertIntakePayload,
  buildVectorDecisionCreatedPayload,
  buildVectorWebhookDecisionMessage,
  compactRulesMarkdown,
  emptyState,
  formatVectorResolution,
  isAdvisorDestination,
  isMasterDestination,
  isVectorDecisionTerminal,
  makeOutboxItem,
  mutateState,
  normalizeEnvironment,
  outboxKey,
  planExecution,
  resolveRequesterDestination,
  resolveSenderName,
  shouldRetryFailedDirectDelivery,
  validateConfig,
} from "./mop/core.ts";

function fixture(extra = {}) {
  const config = {
    space: "demo",
    project: "/example/repo",
    master: { thread: "master-thread", environment: "env-master" },
    governor: "gov-thread",
    verifier: {
      project: "/example/repo",
      instanceId: "codex",
      model: "gpt-6.2-sol",
      limit: 3,
      instructions: "Check tests and edge cases.",
    },
    ...extra,
  };
  let state = emptyState();
  state = mutateState(config, state, {
    kind: "upsert_puppet",
    name: "ui",
    thread: "thread-ui",
    role: "ws",
    topics: ["ui", "dashboard"],
    notes: "Web frontend",
  }).state;
  state = mutateState(config, state, {
    kind: "upsert_puppet",
    name: "billing",
    thread: "thread-billing",
    environment: "env-linux",
    role: "goal",
    topics: ["billing", "invoices"],
  }).state;
  state = mutateState(config, state, {
    kind: "upsert_puppet",
    name: "watch",
    thread: "thread-scout",
    role: "scout",
    topics: ["prod"],
  }).state;
  return { config, state };
}

test("config validation rejects invalid spaces and governor-as-master", () => {
  const cfg = validateConfig({
    space: "demo",
    project: "/example/repo",
    master: "master-thread",
    governor: "gov-thread",
  });
  assert.equal(cfg.master.thread, "master-thread");
  assert.equal(cfg.decisionModel.model, "claude-haiku-5-5");

  assert.throws(
    () =>
      validateConfig({
        space: "demo",
        project: "/example/repo",
        master: "same-thread",
        governor: "same-thread",
      }),
    /Governor cannot be master/,
  );
});

test("puppet add/update/park/remove dynamically updates routing rules and revision", () => {
  const { config, state: initial } = fixture();
  assert.equal(initial.revision, 3);
  assert.ok(initial.rules.some((r) => r.id === "puppet:ui" && r.target === "ui"));
  assert.ok(!initial.rules.some((r) => r.target === "watch")); // scouts don't own work routes

  // Updating topics replaces auto rule immediately
  const updated = mutateState(config, initial, {
    kind: "upsert_puppet",
    name: "ui",
    topics: ["ui", "design-system"],
  }).state;
  assert.equal(updated.revision, 4);
  const uiRule = updated.rules.find((r) => r.id === "puppet:ui");
  assert.deepEqual(uiRule.topics, ["ui", "design-system"]);

  // Custom rule survives puppet update, removed when puppet is removed
  const withCustom = mutateState(config, updated, {
    kind: "add_rule",
    id: "css-rule",
    match: "CSS regressions",
    target: "ui",
  }).state;
  assert.ok(withCustom.rules.some((r) => r.id === "css-rule"));

  const parked = mutateState(config, withCustom, { kind: "park_puppet", name: "ui" }).state;
  assert.equal(parked.puppets.ui.status, "parked");

  const removed = mutateState(config, parked, { kind: "remove_puppet", name: "ui" }).state;
  assert.equal(removed.puppets.ui, undefined);
  assert.ok(!removed.rules.some((r) => r.target === "ui"));

  // Governor cannot be registered as a puppet
  assert.throws(
    () =>
      mutateState(config, removed, {
        kind: "upsert_puppet",
        name: "bad",
        thread: "gov-thread",
        role: "ws",
      }),
    /Governor/,
  );
});

test("decision prompt includes live ROUTING.md, tracked puppets, and incoming message", () => {
  const { config, state } = fixture();
  const prompt = buildDecisionPrompt(
    config,
    state,
    { from: "master", message: "Fix dashboard chart overlap" },
    "# Routing\n- dashboard -> ui (`thread-ui`)",
    "/state/ROUTING.md",
  );
  assert.match(prompt, /ROUTING\.md/);
  assert.match(prompt, /dashboard -> ui/);
  assert.match(prompt, /Fix dashboard chart overlap/);
  assert.match(prompt, /"name":"billing"/);
});

test("case 1: blocker or decision escalates to master (with linked environment)", () => {
  const { config, state } = fixture();
  const plan = planExecution(
    config,
    state,
    { from: "ui", fromThread: "thread-ui", message: "Need API key approval" },
    { action: "escalate_master", summary: "UI blocked on API key approval", reason: "needs decision" },
  );
  assert.equal(plan.kind, "escalate_master");
  assert.equal(plan.deliveries.length, 1);
  assert.equal(plan.deliveries[0].thread, "master-thread");
  assert.equal(plan.deliveries[0].environment, "env-master");
});

test("case 2: work item from master routes to active puppet or ROUTING.md thread; parked bounces to master", () => {
  const { config, state } = fixture();

  // Route to registered linked puppet
  const routed = planExecution(
    config,
    state,
    { from: "master", message: "Fix invoice rounding" },
    { action: "route_work", targetPuppet: "billing", priority: "P1", summary: "Fix invoice rounding" },
  );
  assert.equal(routed.kind, "route_work");
  assert.equal(routed.deliveries[0].thread, "thread-billing");
  assert.equal(routed.deliveries[0].environment, "env-linux");

  // Route directly via thread ID read from ROUTING.md (even if not in store)
  const fromDoc = planExecution(
    config,
    state,
    { from: "master", message: "Check search indexing" },
    {
      action: "route_work",
      targetPuppet: "search",
      targetThread: "thread-search-9",
      targetEnvironment: "env-linux",
      summary: "Check search indexing",
    },
  );
  assert.equal(fromDoc.kind, "route_work");
  assert.equal(fromDoc.deliveries[0].thread, "thread-search-9");
  assert.equal(fromDoc.deliveries[0].environment, "env-linux");

  // Parked puppet bounces to Master instead of waking parked work
  const parkedState = mutateState(config, state, { kind: "park_puppet", name: "ui" }).state;
  const bounced = planExecution(
    config,
    parkedState,
    { from: "master", message: "Update nav bar" },
    { action: "route_work", targetPuppet: "ui", summary: "Update nav bar" },
  );
  assert.equal(bounced.kind, "escalate_master");
  assert.equal(bounced.deliveries[0].thread, "master-thread");
  assert.match(bounced.deliveries[0].text, /parked/);

  // Never allow routing to governor even via targetThread
  assert.throws(
    () =>
      planExecution(
        config,
        state,
        { from: "master", message: "Test" },
        { action: "route_work", targetThread: "gov-thread", summary: "Test" },
      ),
    /Governance is audit-only/,
  );
});

test("case 3: launch_thread validates role, slug, and environment", () => {
  const { config, state } = fixture();
  const plan = planExecution(
    config,
    state,
    { from: "master", message: "Launch a new analytics WS" },
    {
      action: "launch_thread",
      puppetName: "analytics",
      role: "ws",
      topics: ["analytics", "metrics"],
      environment: "env-linux",
      title: "WS Analytics",
      prompt: "Own analytics workstream.",
      worktree: "origin/main",
      branch: "ws/analytics",
    },
  );
  assert.equal(plan.kind, "launch_thread");
  assert.equal(plan.launch.puppetName, "analytics");
  assert.equal(plan.launch.environment, "env-linux");
  assert.deepEqual(plan.launch.topics, ["analytics", "metrics"]);
});

test("case 4: scout alert sends to WS and notifies master on high severity or missing owner", () => {
  const { config, state } = fixture();

  // P1 with active owner -> owner only
  const p1 = planExecution(
    config,
    state,
    { from: "watch", message: "UI 5xx spike" },
    { action: "scout_alert", targetPuppet: "ui", severity: "P1", notifyMaster: false, summary: "UI 5xx spike" },
  );
  assert.deepEqual(
    p1.deliveries.map((d) => d.thread),
    ["thread-ui"],
  );

  // P0 with active owner -> owner + master
  const p0 = planExecution(
    config,
    state,
    { from: "watch", message: "Billing outage" },
    { action: "scout_alert", targetPuppet: "billing", severity: "P0", notifyMaster: false, summary: "Billing outage" },
  );
  assert.deepEqual(
    p0.deliveries.map((d) => d.thread),
    ["thread-billing", "master-thread"],
  );

  // Unowned alert -> master only
  const unowned = planExecution(
    config,
    state,
    { from: "watch", message: "Unknown service crash" },
    { action: "scout_alert", severity: "P2", notifyMaster: false, summary: "Unknown service crash" },
  );
  assert.deepEqual(
    unowned.deliveries.map((d) => d.thread),
    ["master-thread"],
  );
});

test("verify_pr is removed; coordinator rejects verify_pr and directs puppets to use delegate_task", () => {
  const { config, state } = fixture();
  assert.throws(
    () =>
      planExecution(
        config,
        state,
        { from: "billing", message: "PR ready for review" },
        { action: "verify_pr", prUrl: "https://github.com/owner/repo/pull/99" },
      ),
    /Unsupported decision action: verify_pr/,
  );
  const prompt = buildDecisionPrompt(config, state, { from: "billing", message: "VERIFY REQUEST" });
  assert.match(prompt, /Coordinator no longer runs verify_pr/);
  assert.match(prompt, /independent read-only delegate_task/);
  const src = readFileSync(new URL("./coordinator.ts", import.meta.url), "utf8");
  assert.doesNotMatch(src, /"verify_pr"/);
  assert.doesNotMatch(src, /agent\("verify"/);
});

test("case 6: deployment_watch routes to active watcher scout or escalates to master", () => {
  const { config, state } = fixture();

  // Deploy request with active watcher scout -> notifies both watcher scout and Master
  const deployReq = planExecution(
    config,
    state,
    { from: "billing", message: "Deploy request for PR #99 at abc123" },
    {
      action: "deployment_watch",
      targetPuppet: "watch",
      notifyMaster: true,
      summary: "Deploy request for PR #99 at abc123",
    },
  );
  assert.equal(deployReq.kind, "deployment_watch");
  assert.deepEqual(
    deployReq.deliveries.map((d) => d.thread),
    ["thread-scout", "master-thread"],
  );

  // Active watcher scout in roster (watch-only)
  const routed = planExecution(
    config,
    state,
    { from: "billing", message: "Watch prod deploy for commit abc123" },
    { action: "deployment_watch", targetPuppet: "watch", summary: "Watch prod deploy for commit abc123" },
  );
  assert.equal(routed.kind, "deployment_watch");
  assert.deepEqual(
    routed.deliveries.map((d) => d.thread),
    ["thread-scout"],
  );

  // Active watcher scout from ROUTING.md on linked environment
  const linked = planExecution(
    config,
    state,
    { from: "billing", message: "Watch EU rollout" },
    {
      action: "deployment_watch",
      targetPuppet: "release-watch",
      targetThread: "thread-rel-scout",
      targetEnvironment: "env-linux",
      summary: "Watch EU rollout",
    },
  );
  assert.equal(linked.kind, "deployment_watch");
  assert.equal(linked.deliveries[0].thread, "thread-rel-scout");
  assert.equal(linked.deliveries[0].environment, "env-linux");

  // Parked watcher scout -> escalates to Master
  const parked = mutateState(config, state, { kind: "park_puppet", name: "watch" }).state;
  const escalatedParked = planExecution(
    config,
    parked,
    { from: "billing", message: "Watch prod deploy" },
    { action: "deployment_watch", targetPuppet: "watch", summary: "Watch prod deploy" },
  );
  assert.equal(escalatedParked.kind, "escalate_master");
  assert.equal(escalatedParked.deliveries[0].thread, "master-thread");
  assert.match(escalatedParked.deliveries[0].text, /parked/);

  // No watcher scout configured -> escalates to Master
  const escalatedMissing = planExecution(
    config,
    state,
    { from: "billing", message: "Watch prod deploy" },
    { action: "deployment_watch", summary: "Watch prod deploy" },
  );
  assert.equal(escalatedMissing.kind, "escalate_master");
  assert.equal(escalatedMissing.deliveries[0].thread, "master-thread");
  assert.match(escalatedMissing.deliveries[0].text, /no active watcher scout/);
});

test("coord.py and report.py compile cleanly", () => {
  execFileSync("python3", ["-m", "py_compile", "mop/coord.py", "mop/report.py"], {
    cwd: new URL(".", import.meta.url),
  });
});

test("linked relay advances to a fresh agent step key on workflow resume", async () => {
  const { readFileSync } = await import("node:fs");
  const src = readFileSync(new URL("./coordinator.ts", import.meta.url), "utf8");
  assert.match(src, /MAX_RELAY_ATTEMPTS/);
  assert.match(src, /"-r" \+ attempt/);
  assert.match(src, /failedAttempt/);
  assert.match(src, /normalizeEnvironment\(\s*isMaster \? currentCfg\.master\.environment : msg\.environment/);
  assert.match(src, /normalizeEnvironment\(launch\.environment/);
});

test("local environment sentinels and local host ID normalize to undefined; targetThread resolves canonical puppet name", () => {
  assert.equal(normalizeEnvironment("local"), undefined);
  assert.equal(normalizeEnvironment(" LOCAL "), undefined);
  assert.equal(normalizeEnvironment("localhost"), undefined);
  assert.equal(normalizeEnvironment("self"), undefined);
  assert.equal(normalizeEnvironment("none"), undefined);
  assert.equal(normalizeEnvironment("null"), undefined);
  assert.equal(normalizeEnvironment(""), undefined);
  assert.equal(normalizeEnvironment("env-self", "env-self"), undefined);
  assert.equal(normalizeEnvironment("env-remote", "env-self"), "env-remote");

  const { config, state } = fixture({ environment: "env-self" });

  // deployment_watch with targetEnvironment="local" on an untracked ROUTING.md thread -> local delivery (no environment)
  const watchLocal = planExecution(
    config,
    state,
    { from: "billing", message: "Watch release" },
    {
      action: "deployment_watch",
      targetThread: "thread-untracked-scout",
      targetEnvironment: "local",
      summary: "Watch release",
    },
  );
  assert.equal(watchLocal.kind, "deployment_watch");
  assert.equal(watchLocal.deliveries[0].thread, "thread-untracked-scout");
  assert.equal(watchLocal.deliveries[0].environment, undefined);
  assert.equal("environment" in watchLocal.deliveries[0], false);

  // deployment_watch with targetThread matching a registered puppet resolves canonical puppet name instead of raw thread ID
  const watchByThread = planExecution(
    config,
    state,
    { from: "billing", message: "Watch release" },
    {
      action: "deployment_watch",
      targetThread: "thread-scout",
      targetEnvironment: "local",
      summary: "Watch release",
    },
  );
  assert.equal(watchByThread.kind, "deployment_watch");
  assert.equal(watchByThread.targetPuppet, "watch");
  assert.equal(watchByThread.deliveries[0].label, "watch-watch");
  assert.equal(watchByThread.deliveries[0].environment, undefined);

  // targetThread matching a parked puppet respects parked status
  const parkedState = mutateState(config, state, { kind: "park_puppet", name: "watch" }).state;
  const watchParkedByThread = planExecution(
    config,
    parkedState,
    { from: "billing", message: "Watch release" },
    {
      action: "deployment_watch",
      targetThread: "thread-scout",
      targetEnvironment: "local",
      summary: "Watch release",
    },
  );
  assert.equal(watchParkedByThread.kind, "escalate_master");
  assert.match(watchParkedByThread.deliveries[0].text, /parked/);

  // launch_thread strips "local" and matching cfg.environment
  const launchLocal = planExecution(
    config,
    state,
    { from: "master", message: "Start local scout" },
    {
      action: "launch_thread",
      puppetName: "local-scout",
      role: "scout",
      environment: "local",
      prompt: "Watch releases.",
    },
  );
  assert.equal(launchLocal.launch.environment, undefined);

  // upsert_puppet never persists "local"
  const upserted = mutateState(config, state, {
    kind: "upsert_puppet",
    name: "ui",
    environment: "local",
  });
  assert.equal(upserted.puppet.environment, undefined);
  assert.equal("environment" in upserted.puppet, false);

  // decision prompt does not label local puppets with "environment":"local"
  const prompt = buildDecisionPrompt(config, state, { from: "master", message: "hi" });
  assert.doesNotMatch(prompt, /"environment":"local"/);
});

test("coord.py surfaces detail on non-completed runs and rejects unknown rule add targets before starting workflow", () => {
  const out = execFileSync(
    "python3",
    [
      "-c",
      `
import importlib.util, json, pathlib, sys
spec = importlib.util.spec_from_file_location("coord", "mop/coord.py")
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)

# 1) start_and_wait includes detail when paused, omits when completed
calls = []
def fake_t3(cfg, *args):
    calls.append(args)
    if args[0] == "start":
        return {"run": {"runId": "r1", "status": "paused", "result": None, "detail": "boom"}}
    return {}
mod.t3 = fake_t3
paused = mod.start_and_wait({}, "mop-demo", "k1", {}, wait=True)
assert paused == {"runId": "r1", "status": "paused", "result": None, "detail": "boom"}, paused

def fake_t3_ok(cfg, *args):
    return {"run": {"runId": "r2", "status": "completed", "result": {"ok": True}, "detail": "done"}}
mod.t3 = fake_t3_ok
ok = mod.start_and_wait({}, "mop-demo", "k2", {}, wait=True)
assert ok == {"runId": "r2", "status": "completed", "result": {"ok": True}}, ok

# 2) rule add with invalid target fails before starting workflow
started = []
def fake_t3_rule(cfg, *args):
    if args[:2] == ("store", "list"):
        return [{"key": "mop/demo/state", "value": {"puppets": {"ui": {}}}}]
    started.append(args)
    return {"run": {"runId": "r3", "status": "completed", "result": {}}}
mod.load_config = lambda: {"space": "demo"}
mod.t3 = fake_t3_rule
sys.argv = ["coord.py", "rule", "add", "r-bad", "--match", "x", "--target", "verify_pr"]
try:
    mod.main()
    raise AssertionError("expected SystemExit")
except SystemExit as exc:
    assert "must be 'master' or a registered puppet name" in str(exc), exc
assert started == [], started
print("OK")
`,
    ],
    { cwd: new URL(".", import.meta.url), encoding: "utf8" },
  );
  assert.equal(out.trim(), "OK");
});

test("resolveTarget rejects contradictory targetPuppet and targetThread instead of silently misrouting", () => {
  const { config, state } = fixture();
  assert.throws(
    () =>
      planExecution(
        config,
        state,
        { from: "watch", message: "P1 billing alert" },
        {
          action: "route_work",
          targetPuppet: "ui",
          targetThread: "thread-billing",
          summary: "P1 billing alert",
        },
      ),
    /Conflicting targetPuppet 'ui' \(thread-ui\) and targetThread 'thread-billing'/,
  );

  // Matching targetPuppet and targetThread still succeeds
  const ok = planExecution(
    config,
    state,
    { from: "watch", message: "UI work" },
    {
      action: "route_work",
      targetPuppet: "ui",
      targetThread: "thread-ui",
      summary: "UI work",
    },
  );
  assert.equal(ok.kind, "route_work");
  assert.equal(ok.deliveries[0].thread, "thread-ui");
});

test("master outbox helpers identify remote master and build validated outbox items", () => {
  const { config } = fixture({ environment: "env-linux" });
  assert.equal(
    isMasterDestination(config, { thread: "master-thread", environment: "env-master" }),
    true,
  );
  assert.equal(
    isMasterDestination(config, { thread: "master-thread", environment: "env-other" }),
    false,
  );
  assert.equal(
    isMasterDestination(config, { thread: "thread-ui", environment: "env-master" }),
    false,
  );

  const item = makeOutboxItem(
    "run123456",
    "escalate_master",
    0,
    { thread: "master-thread", environment: "env-master", text: "Blocked on approval" },
    "Environment unreachable",
    1700000000000,
  );
  assert.equal(item.status, "pending");
  assert.equal(item.clientRequestId, "coord-run123456-escalate_master-0");
  assert.equal(outboxKey(item.id), "outbox/master/" + item.id);
  assert.throws(() => outboxKey("../escape"), /Invalid outbox item ID/);
});

test("decisionModel defaults bound concurrency and timeout; coordinator.ts pools decide, guards replay snapshots, and flushes outbox to live master", async () => {
  const defaultCfg = validateConfig({
    space: "demo",
    project: "/example/repo",
    master: "master-thread",
  });
  assert.equal(defaultCfg.decisionModel.limit, 4);
  assert.equal(defaultCfg.decisionModel.timeout, "8 minutes");

  const customCfg = validateConfig({
    space: "demo",
    project: "/example/repo",
    master: "master-thread",
    decisionModel: { model: "claude-haiku-5-5", limit: 3, timeout: "4 minutes" },
  });
  assert.equal(customCfg.decisionModel.limit, 3);
  assert.equal(customCfg.decisionModel.timeout, "4 minutes");

  const { readFileSync } = await import("node:fs");
  const src = readFileSync(new URL("./coordinator.ts", import.meta.url), "utf8");
  assert.match(src, /within\(\s*name \+ "-deciders",\s*\{\s*limit:\s*decideLimit\s*\}/);
  assert.match(src, /timeout:\s*decideTimeout/);
  assert.match(src, /resumeAfter:\s*\["30 seconds",\s*"2 minutes"\]/);
  assert.match(src, /const targetThread = cfg\.master\.thread \|\| item\.thread;/);
  assert.match(src, /cfg\.master\.environment \?\? item\.environment/);
  assert.match(src, /const isMaster = isMasterDestination\(cfg, msg\) \|\| isMasterDestination\(currentCfg, msg\);/);
  assert.match(src, /const targetThread = isMaster \? currentCfg\.master\.thread : msg\.thread;/);
  assert.match(src, /const clientRequestId = msg\.clientRequestId \|\| "coord-" \+ runId \+ "-" \+ label \+ "-" \+ i;/);
  assert.match(src, /clientRequestId:\s*"coord-" \+ run\.id \+ "-" \+ i,/);
});

test("compactRulesMarkdown extracts active rules, skips retired ones, and keeps newest on truncation", () => {
  const md = [
    "# Fleet Rules",
    "### r-old: Old rule",
    "- id: r-old",
    "- status: retired",
    "- applies: all",
    "Retired body.",
    "",
    "### r-trace: Always trace root cause",
    "- id: r-trace",
    "- status: active",
    "- applies: all",
    "- updated: 2026-12-14T00:00:00Z",
    "- by: coordinator",
    "",
    "Never close a failure until the underlying root cause is confirmed.",
    "",
    "### r-auto-merge: Non-migration PRs",
    "- id: r-auto-merge",
    "- status: active",
    "Arm auto-merge directly once checks and reviews pass.",
  ].join("\n");

  const compact = compactRulesMarkdown(md);
  assert.doesNotMatch(compact, /r-old/);
  assert.doesNotMatch(compact, /updated:/);
  assert.match(compact, /- \*\*r-trace\*\*: Never close a failure until the underlying root cause is confirmed\./);
  assert.match(compact, /- \*\*r-auto-merge\*\*: Arm auto-merge directly once checks and reviews pass\./);

  const truncated = compactRulesMarkdown(md, 90);
  assert.match(truncated, /^\.\.\.\(older rules omitted\)\.\.\.\n/);
  assert.match(truncated, /auto-merge/);
});

test("enforce_rule bounces standing-rule violations directly to sender without waking Master", () => {
  const { config, state } = fixture();
  const prompt = buildDecisionPrompt(
    config,
    state,
    { from: "ui", fromThread: "thread-ui", message: "Closing alert with root cause unconfirmed." },
    "# Routing Rules",
    "/state/ROUTING.md",
    "### r-trace\n- id: r-trace\n- status: active\nAlways trace root cause before closing.",
  );
  assert.match(prompt, /1\. enforce_rule/);
  assert.match(prompt, /## Standing Rules \(live — enforce directly via enforce_rule\)/);
  assert.match(prompt, /Always trace root cause before closing/);

  // Reply directly to sender via fromThread (local)
  const bounceSender = planExecution(
    config,
    state,
    { from: "ui", fromThread: "thread-ui", message: "Closing alert with root cause unconfirmed." },
    {
      action: "enforce_rule",
      ruleId: "r-trace",
      directive: "Do not close this alert yet — trace and confirm the root cause first.",
    },
  );
  assert.equal(bounceSender.kind, "enforce_rule");
  assert.equal(bounceSender.ruleId, "r-trace");
  assert.equal(bounceSender.deliveries.length, 1);
  assert.equal(bounceSender.deliveries[0].thread, "thread-ui");
  assert.equal(bounceSender.deliveries[0].environment, undefined);
  assert.match(bounceSender.deliveries[0].text, /\[Coordinator standing rule \[r-trace\]\] Do not close this alert yet/);

  // Reply directly to linked sender resolved from puppet roster when fromThread is omitted
  const bounceRemote = planExecution(
    config,
    state,
    { from: "billing", message: "Requesting human merge approval for non-migration PR #42." },
    {
      action: "enforce_rule",
      ruleId: "r-no-human-approval-non-migration-pr",
      directive: "No human approval is required for non-migration PRs; arm --auto directly once checks and reviews pass.",
    },
  );
  assert.equal(bounceRemote.kind, "enforce_rule");
  assert.equal(bounceRemote.deliveries.length, 1);
  assert.equal(bounceRemote.deliveries[0].thread, "thread-billing");
  assert.equal(bounceRemote.deliveries[0].environment, "env-linux");

  // Unresolvable sender falls back cleanly to escalate_master
  const fallback = planExecution(
    config,
    state,
    { from: "unknown-caller", message: "Closing alert." },
    {
      action: "enforce_rule",
      ruleId: "r-trace",
      directive: "Trace root cause first.",
    },
  );
  assert.equal(fallback.kind, "escalate_master");
  assert.equal(fallback.deliveries[0].thread, "master-thread");

  // Never delivers to governor
  assert.throws(
    () =>
      planExecution(
        config,
        state,
        { from: "gov", fromThread: "gov-thread", message: "test" },
        { action: "enforce_rule", directive: "Enforce rule." },
      ),
    /Governance is audit-only/,
  );
});

test("route_work suppresses self-loops and decision prompt routes FYI notices to noop", () => {
  const { config, state } = fixture();
  const selfLoop = planExecution(
    config,
    state,
    { from: "ui", fromThread: "thread-ui", message: "Triage result: already merged." },
    { action: "route_work", targetPuppet: "ui", summary: "Triage result" },
  );
  assert.equal(selfLoop.kind, "noop");
  assert.equal(selfLoop.deliveries.length, 0);
  assert.match(selfLoop.reason, /Self-loop/);

  const prompt = buildDecisionPrompt(config, state, { from: "watch", message: "Record only, FYI." });
  assert.match(prompt, /Never route a message back to the sender's own thread/);
  assert.match(prompt, /record-only notice.*never escalate_master/i);
  assert.match(prompt, /Do NOT route production incidents or scout alerts to active goal threads \(role=goal\) unless the goal is explicitly in its post-deploy monitoring phase/);
  assert.match(prompt, /NEVER bounce enforce_rule back to the auditor/);
  // Source guards coordinator.ts against pre-upgrade load snapshots lacking rules
  const src = readFileSync(new URL("./coordinator.ts", import.meta.url), "utf8");
  assert.match(src, /typeof rules\?\.text === "string" \? rules\.text : readRulesMarkdown\(cfg\)\.text/);
  assert.match(src, /routing\?\.text \?\? ""/);
  // Decide runs full-access to send directly via t3_thread_send(mode: "auto") and records deliveries/outbox
  assert.match(src, /agent\("decide",[\s\S]*?runtimeMode: "full-access"/);
  assert.match(src, /"record-direct-deliveries"/);
  assert.match(src, /"send-" \+ label \+ "-" \+ i \+ "-cli"/);
  assert.match(src, /agent\("flush-batch"/);
  assert.match(src, /cfg\.relayModel \?\? cfg\.decisionModel/);
  assert.match(src, /mode: "auto"/);
  assert.doesNotMatch(src, /makeOutboxItem\(\s*\{/);
  // Direct-delivery retries use a distinct "-retry" label so index 0 never collides with delivery/.../0
  assert.match(src, /decision\.value\.action \+ "-retry"/);
  assert.match(src, /directDeliverySchema = Schema\.Struct\(\{[\s\S]*?environment: optNullableStr/);

  // Optional relayModel and fallbackDecisionModel are preserved by validateConfig
  const relayCfg = validateConfig({
    space: "demo",
    project: "/example/repo",
    master: "master-thread",
    relayModel: { instanceId: "codex", model: "gpt-6.2-sol" },
    fallbackDecisionModel: { instanceId: "codex", model: "gpt-6.2-sol", timeout: "3 minutes" },
  });
  assert.equal(relayCfg.relayModel.instanceId, "codex");
  assert.equal(relayCfg.relayModel.model, "gpt-6.2-sol");
  assert.equal(relayCfg.fallbackDecisionModel.model, "gpt-6.2-sol");
  assert.equal(relayCfg.fallbackDecisionModel.timeout, "3 minutes");
  assert.match(src, /agent\("decide-fallback"/);
  assert.match(src, /agent\("decide-retry"/);
  assert.match(src, /Effect\.catch\(/);
  assert.doesNotMatch(src, /Effect\.catchAll\b/);
  assert.match(src, /const relaySpec = currentCfg\.relayModel \?\? currentCfg\.decisionModel/);

  // Decision prompt includes direct-send instructions, Master route, forbidden governor, and runId
  const directPrompt = buildDecisionPrompt(
    config,
    state,
    { from: "watch", message: "Alert" },
    "",
    "",
    "",
    "run-123",
  );
  assert.match(directPrompt, /send any message deliveries directly via t3_thread_send/);
  assert.match(directPrompt, /clientRequestId: "coord-run-123-<index>"/);
  assert.match(directPrompt, /always pass `message` \(never `text`\) and `environmentId` \(never `environment`/);
  assert.match(directPrompt, /never call t3_submit_output in parallel with t3_thread_send/);
  assert.match(directPrompt, /## Master route/);
  assert.match(directPrompt, /## Forbidden governor thread \(NEVER message\)/);

  // update_puppet accepts targetPuppet / targetThread / targetEnvironment aliases
  const removeByTarget = planExecution(
    config,
    state,
    { from: "master", message: "Retire ui" },
    { action: "update_puppet", op: "remove", targetPuppet: "ui", notes: "retired" },
  );
  assert.equal(removeByTarget.kind, "update_puppet");
  assert.equal(removeByTarget.mutation.kind, "remove_puppet");
  assert.equal(removeByTarget.mutation.name, "ui");
  const mutated = mutateState(config, state, removeByTarget.mutation);
  assert.equal(mutated.changed, true);
  assert.equal("ui" in mutated.state.puppets, false);
});

test("coord.py log summarizes routing runs, target load, queued waits, and paused runs", () => {
  const out = execFileSync(
    "python3",
    [
      "-c",
      `
import importlib.util, io, json, sys
from contextlib import redirect_stdout
from datetime import datetime, timezone
spec = importlib.util.spec_from_file_location("coord", "mop/coord.py")
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)
now = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
def fake_t3(cfg, *args):
    if args == ("list",):
        return [
            {"runId": "r1", "workflow": "mop-demo", "status": "completed", "startedAt": now, "result": {"status": "delivered", "action": "scout_alert"}},
            {"runId": "r2", "workflow": "mop-demo", "status": "waiting", "startedAt": now, "detail": "queue mop-demo-deciders"},
            {"runId": "r3", "workflow": "mop-demo", "status": "paused", "startedAt": now, "detail": "5m timeout", "pauses": 1, "updatedAt": now},
            {"runId": "other", "workflow": "unrelated", "status": "completed", "startedAt": now},
        ]
    if args == ("store", "list", "mop/demo/delivery/"):
        return [
            {"key": "mop/demo/delivery/r1/scout_alert/0", "value": {"thread": "thread-ui", "label": "alert-ui", "text": "P2 alert on ui"}},
            {"key": "mop/demo/delivery/r1/scout_alert/1", "value": {"thread": "master-thread", "label": "alert-master", "text": "P2 alert master"}},
        ]
    raise AssertionError(args)
mod.load_config = lambda: {"space": "demo"}
mod.t3 = fake_t3
sys.argv = ["coord.py", "log", "--hours", "4", "--limit", "10"]
buf = io.StringIO()
with redirect_stdout(buf):
    mod.main()
data = json.loads(buf.getvalue())
assert data["totalRuns"] == 3, data
assert data["byStatus"] == {"completed": 1, "waiting": 1, "paused": 1}, data
assert data["byTarget"] == {"alert-ui": 1, "alert-master": 1}, data
assert len(data["queued"]) == 1 and data["queued"][0]["detail"] == "queue mop-demo-deciders", data
assert len(data["paused"]) == 1 and data["paused"][0]["runId"] == "r3", data
assert len(data["recent"]) == 3, data
print("OK")
`,
    ],
    { cwd: new URL(".", import.meta.url), encoding: "utf8" },
  );
  assert.equal(out.trim(), "OK");
});

test("optional vector config, prompt guidance, resolution formatting, and webhook routing", () => {
  // Vector enabled allows omitting master thread
  const vecOnly = validateConfig({
    space: "demo",
    project: "/example/repo",
    vector: { enabled: true, url: "http://127.0.0.1:4310/", waitTimeoutSeconds: 45, maxWaitPolls: 20 },
  });
  assert.equal(vecOnly.master, null);
  assert.equal(vecOnly.vector.enabled, true);
  assert.equal(vecOnly.vector.url, "http://127.0.0.1:4310");
  assert.equal(vecOnly.vector.waitTimeoutSeconds, 45);
  assert.equal(vecOnly.vector.maxWaitPolls, 20);
  assert.equal(vecOnly.vector.fallbackToMaster, false);
  assert.equal(isMasterDestination(vecOnly, { thread: "any" }), false);

  // Invalid vector URL rejected
  assert.throws(
    () =>
      validateConfig({
        space: "demo",
        project: "/example/repo",
        vector: { enabled: true, url: "ftp://invalid" },
      }),
    /Invalid vector url/,
  );

  // Prompt includes Vector MCP rules only when enabled
  const state = emptyState();
  const promptWithVec = buildDecisionPrompt(vecOnly, state, { from: "ui", message: "Need deploy approval" });
  assert.match(promptWithVec, /record_decision/);
  assert.match(promptWithVec, /record_alert/);
  assert.match(promptWithVec, /record_update/);
  assert.match(promptWithVec, /ALWAYS include the exact Vector `itemId` \(`alt_\.\.\.`\)/);
  assert.match(promptWithVec, /update_item.*status: "acknowledged".*status: "resolved"/);
  assert.match(promptWithVec, /vectorItemId/);

  const { config: nonVec } = fixture();
  const promptWithoutVec = buildDecisionPrompt(nonVec, state, { from: "ui", message: "Need deploy approval" });
  assert.doesNotMatch(promptWithoutVec, /Vector MCP rules/);

  // Terminal detection & resolution formatting
  assert.equal(isVectorDecisionTerminal({ status: "pending" }), false);
  assert.equal(isVectorDecisionTerminal({ status: "approved" }), true);
  assert.equal(
    isVectorDecisionTerminal({ status: "pending", latestResolution: { action: "denied" } }),
    true,
  );

  const approvedText = formatVectorResolution(
    { id: "dec_123", title: "Deploy v2" },
    { action: "approved", note: "Ship US first." },
  );
  assert.match(approvedText, /\[Coordinator decision approved\] Deploy v2 \(dec_123\)/);
  assert.match(approvedText, /User note \(follow verbatim\): Ship US first\./);

  const heldText = formatVectorResolution({ id: "dec_456", title: "Pause job" }, { action: "held" });
  assert.match(heldText, /\[Coordinator decision held\]/);
  assert.match(heldText, /Decision deferred by user/);

  // Webhook payload parsing
  const parsed = buildVectorWebhookDecisionMessage({
    itemId: "dec_789",
    item: {
      id: "dec_789",
      title: "Migrate schema",
      source: "db-worker",
      metadata: { requesterThread: "thread-db", requesterEnvironment: "env-linux" },
    },
    resolution: { action: "custom", optionId: "canary", note: "Run 10% canary." },
  });
  assert.equal(parsed.itemId, "dec_789");
  assert.equal(parsed.action, "custom");
  assert.equal(parsed.optionId, "canary");
  assert.equal(parsed.requesterThread, "thread-db");
  assert.equal(parsed.requesterEnvironment, "env-linux");
  assert.match(parsed.text, /\[Coordinator decision custom \[option: canary\]\] Migrate schema \(dec_789\)/);

  // coordinator.ts source wires webhook trigger, durable wait/signal, and HTTP poll fallback
  const src = readFileSync(new URL("./coordinator.ts", import.meta.url), "utf8");
  assert.match(src, /async function waitForVectorDecisionHttp\(/);
  assert.match(src, /wait\("vector-decision",\s*\{/);
  assert.match(src, /"vector-wait-" \+ poll/);
  assert.match(src, /name \+ "-vector-webhook"/);
  assert.match(src, /triggers:\s*\[webhook\("vector"\)\]/);
  assert.match(src, /signal\(\{\s*workflow:\s*name,\s*channel:\s*"vector:" \+ (?:parsed|dec)\.itemId\s*\}/);
  assert.match(src, /op:\s*Schema\.optionalKey\(Schema\.Literals\(\["upsert",\s*"park",\s*"unpark",\s*"remove"\]\)\)/);
  assert.match(src, /vectorItemId\.startsWith\("dec_"\)/);
  assert.doesNotMatch(src, /agent\.try\("send-" \+ label \+ "-" \+ i/);
  assert.match(src, /"send-" \+ label \+ "-" \+ i \+ "-cli"/);
  assert.match(src, /sigStatus === "buffered" &&[\s\S]*(?:parsed|dec)\.requesterThread/);
  assert.match(src, /async function fetchVectorItemHttp\(/);

  // Vector-enabled prompt does not contradict itself with direct Master send on escalate_master
  assert.doesNotMatch(promptWithVec, /2\. escalate_master[\s\S]*Send directly to Master via t3_thread_send/);
  assert.match(promptWithVec, /NEVER send messages to the Master thread from this workflow/);
  assert.match(promptWithVec, /Clearing resolved Vector alerts \(CRITICAL — applies even when action is `noop`\)/);
  assert.match(promptWithVec, /call vector `list_items` \(`type: "alert"`\) to check existing `firing`\/`acknowledged` alerts/);
  assert.match(src, /Coordinator workflow refuses Master delivery when Vector is enabled without fallbackToMaster/);

  // action: "answered" preserves answer field even when note is null
  const answeredParsed = buildVectorWebhookDecisionMessage({
    event: "decision.resolved",
    payload: {
      itemId: "dec_ans1",
      action: "answered",
      answer: "Ignore",
      note: null,
      source: "billing-worker",
      metadata: { requesterThread: "thread-b" },
    },
  });
  assert.equal(answeredParsed.itemId, "dec_ans1");
  assert.equal(answeredParsed.answer, "Ignore");
  assert.match(answeredParsed.text, /\[Coordinator decision answered\] dec_ans1 — Answer: Ignore/);

  // update_puppet normalizes register/delete/case aliases
  const regPlan = planExecution(
    nonVec,
    state,
    { from: "master", message: "Register worker" },
    { action: "update_puppet", op: "Register", targetPuppet: "worker-a", targetThread: "thread-w1", role: "goal" },
  );
  assert.equal(regPlan.kind, "update_puppet");
  assert.equal(regPlan.mutation.kind, "upsert_puppet");
  assert.equal(regPlan.mutation.name, "worker-a");
});

test("remote intake webhook starts main coordinator workflow and coord.py posts to intakeUrl", () => {
  const src = readFileSync(new URL("./coordinator.ts", import.meta.url), "utf8");
  assert.match(src, /const mainWorkflow = workflow\(/);
  assert.match(src, /name \+ "-intake"/);
  assert.match(src, /triggers:\s*\[webhook\("intake"\)\]/);
  assert.match(src, /start\(mainWorkflow,\s*parsed\.incoming,\s*\{\s*key:\s*parsed\.key\s*\}\)/);

  const out = execFileSync(
    "python3",
    [
      "-c",
      `
import importlib.util, io, json, sys
from contextlib import redirect_stdout
spec = importlib.util.spec_from_file_location("coord", "mop/coord.py")
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)
seen = {}
class FakeResp:
    status = 202
    def __enter__(self): return self
    def __exit__(self, *a): return False
    def read(self): return b'{"runId":"intake-1"}'
def fake_urlopen(req, timeout=None):
    seen["url"] = req.full_url
    seen["headers"] = {k.lower(): v for k, v in req.header_items()}
    seen["body"] = json.loads(req.data.decode("utf-8"))
    seen["timeout"] = timeout
    return FakeResp()
mod.load_config = lambda: {
    "space": "local",
    "environment": "env-remote",
    "intakeUrl": "http://127.0.0.1:3773/api/hooks/demo-intake",
}
mod.t3 = lambda *a, **kw: (_ for _ in ()).throw(AssertionError("should not invoke local t3 cli"))
mod.urllib.request.urlopen = fake_urlopen
sys.argv = ["coord.py", "send", "--from", "worker-1", "--thread", "thread-1", "--key", "k-123", "Hello hub"]
buf = io.StringIO()
with redirect_stdout(buf):
    mod.main()
res = json.loads(buf.getvalue())
assert res["status"] == "submitted" and res["httpStatus"] == 202 and res["key"] == "k-123", res
assert seen["url"] == "http://127.0.0.1:3773/api/hooks/demo-intake", seen
assert seen["headers"]["idempotency-key"] == "k-123", seen["headers"]
assert seen["body"]["from"] == "worker-1", seen["body"]
assert seen["body"]["fromThread"] == "thread-1", seen["body"]
assert seen["body"]["fromEnvironment"] == "env-remote", seen["body"]
assert seen["body"]["message"] == "Hello hub", seen["body"]
print("OK")
`,
    ],
    { cwd: new URL(".", import.meta.url), encoding: "utf8" },
  );
  assert.equal(out.trim(), "OK");
});

test("vector alert.updated webhook builds coordinator intake payload and guards loops/acks", () => {
  // New firing alert routes to coordinator
  const fired = buildVectorAlertIntakePayload({
    eventType: "alert.updated",
    cursor: 42,
    payload: {
      itemId: "alt_123",
      dedupeKey: "prod-api-5xx",
      title: "API 5xx spike",
      summary: "Error rate 4.2% on gateway",
      status: "firing",
      previousStatus: null,
      severity: "P1",
      previousSeverity: null,
      source: "scout-prod-alerts",
      links: [{ label: "Dashboard", url: "https://example.com/dash" }],
      metadata: { requesterThread: "thread-scout-1" },
    },
  });
  assert.equal(fired.route, true);
  assert.equal(fired.key, "vector-alert-alt_123-firing-c42");
  assert.equal(fired.incoming.from, "scout-prod-alerts");
  assert.equal(fired.incoming.fromThread, "thread-scout-1");
  assert.match(fired.incoming.message, /\[Vector Alert P1\] API 5xx spike \(alt_123, dedupeKey=prod-api-5xx\)/);
  assert.match(fired.incoming.message, /do NOT call record_alert again/);

  // Recovery routes with RESOLVED tag
  const resolved = buildVectorAlertIntakePayload({
    eventType: "alert.updated",
    cursor: 43,
    payload: {
      itemId: "alt_123",
      dedupeKey: "prod-api-5xx",
      title: "API 5xx spike",
      summary: "Recovered",
      status: "resolved",
      previousStatus: "firing",
      severity: "P1",
      source: "scout-prod-alerts",
    },
  });
  assert.equal(resolved.route, true);
  assert.match(resolved.incoming.message, /\[Vector Alert RESOLVED\] API 5xx spike/);

  // Acknowledged / silenced skipped
  const acked = buildVectorAlertIntakePayload({
    eventType: "alert.updated",
    payload: { itemId: "alt_123", status: "acknowledged", previousStatus: "firing", severity: "P1" },
  });
  assert.equal(acked.route, false);

  // Coordinator-origin alert skipped to prevent feedback loops
  const loop = buildVectorAlertIntakePayload({
    eventType: "alert.updated",
    payload: {
      itemId: "alt_999",
      status: "firing",
      previousStatus: null,
      severity: "P1",
      metadata: { origin: "coordinator" },
    },
  });
  assert.equal(loop.route, false);

  const src = readFileSync(new URL("./coordinator.ts", import.meta.url), "utf8");
  assert.match(src, /eventType === "alert\.updated"/);
  assert.match(src, /"start-main-from-alert"/);
});

test("resolveSenderName canonicalizes raw thread IDs to puppet slugs and helper role is accepted", () => {
  const { config, state } = fixture();
  const withHelper = mutateState(config, state, {
    kind: "upsert_puppet",
    name: "browser-helper",
    thread: "thread-browser-1",
    role: "helper",
    topics: ["browser"],
  }).state;
  assert.equal(withHelper.puppets["browser-helper"].role, "helper");

  assert.equal(
    resolveSenderName(withHelper, { from: "thread-ui", fromThread: "thread-ui", message: "hi" }),
    "ui",
  );
  assert.equal(
    resolveSenderName(withHelper, { from: "caller", fromThread: "thread-browser-1", message: "hi" }),
    "browser-helper",
  );
  assert.equal(
    resolveSenderName(withHelper, { from: "custom-sender", message: "hi" }),
    "custom-sender",
  );
});

test("resolveRequesterDestination resolves puppet slugs and source fallbacks for vector webhook direct delivery", () => {
  const { config, state } = fixture();
  // Puppet slug passed as requesterThread resolves to thread + environment
  assert.deepEqual(
    resolveRequesterDestination(config, state, "billing", undefined, undefined),
    { thread: "thread-billing", environment: "env-linux" },
  );
  assert.deepEqual(
    resolveRequesterDestination(config, state, "ui", undefined, undefined),
    { thread: "thread-ui" },
  );
  // Missing requesterThread falls back to source slug
  assert.deepEqual(
    resolveRequesterDestination(config, state, null, undefined, "billing"),
    { thread: "thread-billing", environment: "env-linux" },
  );
  // Raw thread ID preserved and inherits environment from matching puppet if omitted
  assert.deepEqual(
    resolveRequesterDestination(config, state, "thread-billing", undefined, undefined),
    { thread: "thread-billing", environment: "env-linux" },
  );
  // Stale or non-canonical requesterThread falls back to live registered puppet from source slug
  assert.deepEqual(
    resolveRequesterDestination(config, state, "stale-or-invalid-thread-id", undefined, "billing"),
    { thread: "thread-billing", environment: "env-linux" },
  );
  // Unregistered raw thread ID without a known source slug is preserved as-is
  assert.deepEqual(
    resolveRequesterDestination(config, state, "ephemeral-thread-1", undefined, "unknown-source"),
    { thread: "ephemeral-thread-1" },
  );
  assert.equal(resolveRequesterDestination(config, state, null, undefined, "unknown-source"), null);

  const src = readFileSync(new URL("./coordinator.ts", import.meta.url), "utf8");
  assert.match(src, /"resolve-vector-requester"/);
  assert.match(src, /resolveRequesterDestination\(/);
});

test("buildLaunchNotification routes launch notices to Vector update when Vector is enabled without fallbackToMaster", () => {
  const launch = {
    puppetName: "ws-auth",
    role: "ws",
    topics: ["auth", "rbac"],
    environment: "env-linux",
  };
  // Vector enabled without fallbackToMaster (even when master is configured) -> Vector update, no Master delivery
  const vecCfg = validateConfig({
    space: "demo",
    project: "/example/repo",
    master: { thread: "master-thread", environment: "env-master" },
    vector: { enabled: true, url: "http://127.0.0.1:4310" },
  });
  const vecNotif = buildLaunchNotification(vecCfg, launch, "thread-auth-1");
  assert.equal(vecNotif.kind, "vector_update");
  assert.equal(vecNotif.item.kind, "update");
  assert.equal(vecNotif.item.severity, "info");
  assert.equal(vecNotif.item.source, "coordinator");
  assert.equal(vecNotif.item.dedupeKey, "launch:ws-auth:thread-auth-1");
  assert.match(vecNotif.item.summary, /Coordinator launched ws 'ws-auth'/);
  assert.match(vecNotif.item.summary, /topics=auth,rbac/);

  // Vector enabled WITH fallbackToMaster -> Master delivery
  const fallbackCfg = validateConfig({
    space: "demo",
    project: "/example/repo",
    master: { thread: "master-thread", environment: "env-master" },
    vector: { enabled: true, url: "http://127.0.0.1:4310", fallbackToMaster: true },
  });
  const fallbackNotif = buildLaunchNotification(fallbackCfg, launch, "thread-auth-1");
  assert.equal(fallbackNotif.kind, "master_delivery");
  assert.equal(fallbackNotif.message.thread, "master-thread");
  assert.equal(fallbackNotif.message.label, "master-routing-sync");

  // Vector disabled with master -> Master delivery
  const { config } = fixture();
  const masterNotif = buildLaunchNotification(config, launch, "thread-auth-1");
  assert.equal(masterNotif.kind, "master_delivery");
  assert.equal(masterNotif.message.thread, "master-thread");

  // No master configured and Vector disabled -> none
  const noneNotif = buildLaunchNotification({ ...config, master: null }, launch, "thread-auth-1");
  assert.equal(noneNotif.kind, "none");

  const src = readFileSync(new URL("./coordinator.ts", import.meta.url), "utf8");
  assert.match(src, /buildLaunchNotification\(/);
  assert.match(src, /"notify-launched-vector"/);
  assert.match(src, /recordVectorItemHttp\(/);
});

test("hybrid route-or-spawn prompt, ephemeral launch_thread defaults, and optional launchModel", () => {
  const { config, state } = fixture({
    launchModel: {
      instanceId: "claudeAgent",
      model: "claude-sonnet-5-6",
      options: { effort: "medium" },
    },
  });
  const cfg = validateConfig(config);
  assert.equal(cfg.launchModel.model, "claude-sonnet-5-6");
  assert.equal(cfg.launchModel.instanceId, "claudeAgent");

  const prompt = buildDecisionPrompt(config, state, { from: "watch", message: "Burst alert" });
  assert.match(prompt, /Hybrid Route-or-Spawn rules/);
  assert.match(prompt, /t3_thread_list.*settled: false/);
  assert.match(prompt, /Strict 1 PR \/ 1 incident = 1 owner/);
  assert.match(prompt, /Warm standing WS by default/);
  assert.match(prompt, /Open-PR counts and cross-domain edges are NOT automatic triggers/);
  assert.match(prompt, /feature sub-workstream/i);
  assert.match(prompt, /Large, multi-PR user goal/);
  assert.match(prompt, /Never spawn `role: "goal"` autonomously/);

  // Ephemeral launch defaults worktree to origin/main and tags notes + notification
  const ephPlan = planExecution(
    config,
    state,
    { from: "watch", message: "CI flake on test suite" },
    {
      action: "launch_thread",
      puppetName: "ci-flake-auth-test",
      role: "ws",
      ephemeral: true,
      topics: ["ci", "flake"],
      title: "Fix flaky auth test",
      prompt: "Fix flaky auth test and unregister when merged.",
    },
  );
  assert.equal(ephPlan.kind, "launch_thread");
  assert.equal(ephPlan.launch.ephemeral, true);
  assert.equal(ephPlan.launch.worktree, "origin/main");
  assert.match(ephPlan.launch.notes, /ephemeral/i);

  const vecCfg = validateConfig({
    space: "demo",
    project: "/example/repo",
    vector: { enabled: true, url: "http://127.0.0.1:4310" },
  });
  const ephNotif = buildLaunchNotification(vecCfg, ephPlan.launch, "thread-eph-1");
  assert.equal(ephNotif.kind, "vector_update");
  assert.match(ephNotif.item.title, /Launched ephemeral ws 'ci-flake-auth-test'/);
  assert.match(ephNotif.item.summary, /worktree=origin\/main/);
  assert.equal(ephNotif.item.metadata.ephemeral, true);

  const src = readFileSync(new URL("./coordinator.ts", import.meta.url), "utf8");
  assert.match(src, /ephemeral: optBool/);
  assert.match(src, /startFromOrigin: true/);
  assert.match(src, /cfg\.launchModel\?\.model/);
});

test("Decision Advisor config, first-line routing, self-loop guard, and vector webhook learning hook", () => {
  const { config, state } = fixture({
    advisor: { thread: "advisor-thread-1" },
    vector: { enabled: true, url: "http://127.0.0.1:4310", fallbackToMaster: false },
  });
  const cfg = validateConfig(config);
  assert.deepEqual(cfg.advisor, { thread: "advisor-thread-1" });
  assert.equal(isAdvisorDestination(cfg, { thread: "advisor-thread-1" }), true);
  assert.equal(isAdvisorDestination(cfg, { thread: "other-thread" }), false);

  // Rejects advisor === governor
  assert.throws(
    () => validateConfig({ ...config, advisor: { thread: "gov-thread" } }),
    /Governor cannot be advisor/,
  );

  // Prompt routes decisions to Advisor first instead of direct Vector record_decision
  const prompt = buildDecisionPrompt(config, state, {
    from: "ui",
    fromThread: "thread-ui",
    message: "DECISION REQUEST — should we split this migration or ship together?",
  });
  assert.match(prompt, /## Advisor route \(first-line decision triage\)/);
  assert.match(prompt, /advisor-thread-1/);
  assert.match(prompt, /Decision Advisor first-line routing/);
  assert.match(prompt, /do \*\*NOT\*\* call Vector `record_decision` directly/);

  // planExecution routes escalate_master from a puppet to Advisor with requester metadata
  const escPlan = planExecution(
    config,
    state,
    { from: "ui", fromThread: "thread-ui", message: "Need decision on option A vs B" },
    { action: "escalate_master", summary: "Option A vs B on feature X" },
  );
  assert.equal(escPlan.kind, "escalate_master");
  assert.equal(escPlan.deliveries.length, 1);
  assert.equal(escPlan.deliveries[0].thread, "advisor-thread-1");
  assert.equal(escPlan.deliveries[0].label, "advisor");
  assert.match(escPlan.deliveries[0].text, /requesterThread=thread-ui/);

  // Self-loop guard: escalate_master originating from Advisor does NOT bounce back to Advisor
  const advisorSelf = planExecution(
    config,
    state,
    { from: "advisor", fromThread: "advisor-thread-1", message: "Fallback escalation" },
    { action: "escalate_master", summary: "Genuine blocker" },
  );
  assert.equal(advisorSelf.deliveries[0].thread, "master-thread");

  // Learning message for decision.resolved webhook
  const learnMsg = buildAdvisorLearningMessage({
    itemId: "dec_1234",
    title: "Approve schema change",
    source: "ui",
    action: "approved",
    optionId: "split",
    note: "Approve prep PR now; hold destructive drop until next week.",
  });
  assert.match(learnMsg, /\[Coordinator advisor-learn\]/);
  assert.match(learnMsg, /dec_1234/);
  assert.match(learnMsg, /option: split/);
  assert.match(learnMsg, /Approve prep PR now; hold destructive drop until next week\./);
  assert.match(learnMsg, /advisor\/precedents\.md/);
  assert.match(learnMsg, /advisor\/decisions\.jsonl/);

  // coordinator.ts wires advisor-learn delivery on decision.resolved webhook and decision.created routing
  const src = readFileSync(new URL("./coordinator.ts", import.meta.url), "utf8");
  assert.match(src, /buildAdvisorLearningMessage\(/);
  assert.match(src, /buildVectorDecisionCreatedPayload\(/);
  assert.match(src, /"vector-webhook-advisor-learn"/);
  assert.match(src, /"vector-webhook-decision-created"/);
  assert.match(src, /routed_to_advisor/);
  assert.match(src, /resolvedByAdvisor/);
  assert.match(src, /isHeldDeferral/);
  assert.match(src, /advisorNotified/);

  // decision.created routes to Advisor and loop-guards advisorReviewed / decision-advisor origin
  const created = buildVectorDecisionCreatedPayload({
    eventType: "decision.created",
    payload: {
      itemId: "dec_9001",
      source: "ui",
      title: "Split migration or ship together?",
      summary: "Need decision on PR split.",
      category: "architecture",
      severity: "P1",
      metadata: { requesterThread: "thread-ui" },
    },
  });
  assert.equal(created.route, true);
  assert.equal(created.itemId, "dec_9001");
  assert.equal(created.requesterThread, "thread-ui");
  assert.match(created.text, /\[Vector Decision CREATED\]/);
  assert.match(created.text, /resolve_decision/);
  assert.match(created.text, /partial_split/);

  const skippedReviewed = buildVectorDecisionCreatedPayload({
    eventType: "decision.created",
    payload: {
      itemId: "dec_9002",
      source: "ui",
      metadata: { advisorReviewed: true, requesterThread: "thread-ui" },
    },
  });
  assert.equal(skippedReviewed.route, false);

  const skippedAdvisorSrc = buildVectorDecisionCreatedPayload({
    eventType: "decision.created",
    payload: {
      itemId: "dec_9003",
      source: "decision-advisor",
      metadata: { requesterThread: "thread-ui" },
    },
  });
  assert.equal(skippedAdvisorSrc.route, false);

  // decision.resolved extracts resolvedBy strictly from resolutionMetadata (not decision metadata)
  const advisorResolved = buildVectorWebhookDecisionMessage({
    event: "decision.resolved",
    payload: {
      itemId: "dec_9001",
      source: "ui",
      action: "answered",
      note: "Ship prep PR now.",
      metadata: { requesterThread: "thread-ui" },
      resolutionMetadata: { resolvedBy: "decision-advisor", advisorReviewed: true },
    },
  });
  assert.equal(advisorResolved.resolvedBy, "decision-advisor");
  assert.equal(advisorResolved.requesterThread, "thread-ui");

  const humanResolved = buildVectorWebhookDecisionMessage({
    event: "decision.resolved",
    payload: {
      itemId: "dec_9004",
      source: "ui",
      action: "approved",
      metadata: { requesterThread: "thread-ui", resolvedBy: "decision-advisor" },
      resolutionMetadata: {},
    },
  });
  assert.equal(humanResolved.resolvedBy, undefined);
});

test("shouldRetryFailedDirectDelivery skips superseded fallback failures and missing-workspace errors", () => {
  // Superseded failure when decide already succeeded on a fallback recipient -> skip retry
  assert.equal(
    shouldRetryFailedDirectDelivery(
      { thread: "thread-broken", status: "failed", error: "transient error" },
      true,
    ),
    false,
  );
  // Permanent missing-workspace / missing-worktree error -> skip retry even if sole attempt
  assert.equal(
    shouldRetryFailedDirectDelivery(
      {
        thread: "thread-broken",
        status: "failed",
        error: "Couldn't recreate the missing workspace of thread thread-broken",
      },
      false,
    ),
    false,
  );
  assert.equal(
    shouldRetryFailedDirectDelivery(
      { thread: "thread-broken", status: "failed", error: "Thread not found" },
      false,
    ),
    false,
  );
  // Transient failure with no accepted fallback -> retry
  assert.equal(
    shouldRetryFailedDirectDelivery(
      { thread: "thread-ok", status: "failed", error: "ETIMEDOUT" },
      false,
    ),
    true,
  );
  const src = readFileSync(new URL("./coordinator.ts", import.meta.url), "utf8");
  assert.match(src, /shouldRetryFailedDirectDelivery\(/);
  assert.match(src, /"failed_skipped"/);
});
