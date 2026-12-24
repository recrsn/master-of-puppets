// Stateless decision-model coordinator workflow for T3 Code.
// Install alongside the adjacent mop/ directory (core.ts, local.json, ROUTING.md).
import { execFile } from "node:child_process";
import { existsSync, readdirSync, readFileSync } from "node:fs";
import { homedir } from "node:os";
import { join } from "node:path";
import { fileURLToPath } from "node:url";
import { promisify } from "node:util";
import {
  buildAdvisorLearningMessage,
  buildDecisionPrompt,
  buildLaunchNotification,
  buildVectorAlertIntakePayload,
  buildVectorDecisionCreatedPayload,
  buildVectorWebhookDecisionMessage,
  emptyState,
  formatVectorResolution,
  isAdvisorDestination,
  isMasterDestination,
  isVectorDecisionTerminal,
  makeOutboxItem,
  mutateState,
  normalizeEnvironment,
  normalizeState,
  outboxKey,
  planExecution,
  resolveRequesterDestination,
  shouldRetryFailedDirectDelivery,
  validateConfig,
} from "./mop/core.ts";

const configPath = new URL("./mop/local.json", import.meta.url);
const defaultRoutingPath = fileURLToPath(new URL("./mop/ROUTING.md", import.meta.url));
const bootConfig = validateConfig(JSON.parse(readFileSync(configPath, "utf8")));

function liveConfig() {
  const next = validateConfig(JSON.parse(readFileSync(configPath, "utf8")));
  if (next.space !== bootConfig.space)
    throw new Error("Reload the workflow after changing space");
  return next;
}

function readRoutingMarkdown(cfg) {
  const path = cfg.routingFile || defaultRoutingPath;
  if (!existsSync(path)) return { path, text: "" };
  return { path, text: readFileSync(path, "utf8") };
}

function readRulesMarkdown(cfg) {
  const defaultDir = join(homedir(), ".local", "state", "master-of-puppets");
  const legacyDir = join(homedir(), ".local", "state", "machine-leases");
  const stateDir =
    process.env.MOP_STATE_DIR ||
    (existsSync(defaultDir) ? defaultDir : process.env.MACHINE_LEASE_DIR || legacyDir);
  const fleetPath = existsSync(join(stateDir, "rules", "FLEET.md"))
    ? join(stateDir, "rules", "FLEET.md")
    : join(stateDir, "rules", "fleet.md");
  const reposDir = join(stateDir, "rules", "repos");
  const repoRulePaths = existsSync(reposDir)
    ? readdirSync(reposDir)
        .filter((f) => f.endsWith(".md"))
        .sort()
        .map((f) => join(reposDir, f))
    : [];
  const paths = Array.isArray(cfg.rulesFiles)
    ? cfg.rulesFiles
    : [fleetPath, join(stateDir, "rules", "machine.md"), ...repoRulePaths];
  const chunks = [];
  for (const p of paths) {
    if (p && existsSync(p)) {
      const content = readFileSync(p, "utf8").trim();
      if (content) chunks.push(content);
    }
  }
  return { paths, text: chunks.join("\n\n") };
}

const prefix = "mop/" + bootConfig.space + "/";
const name = "mop-" + bootConfig.space;

const { workflow, step, store, within, agent, wait, signal, skip, start, webhook, WebhookRequest } = T3;
const json = { returns: Schema.Json };
const entry = (key) => store.entry(prefix + key, Schema.Json);
const stateEntry = entry("state");
const runCli = promisify(execFile);

async function waitForVectorDecisionHttp(vectorUrl, itemId, timeoutSeconds) {
  const url =
    vectorUrl.replace(/\/+$/, "") +
    "/api/items/" +
    encodeURIComponent(itemId) +
    "/wait?timeout=" +
    encodeURIComponent(String(timeoutSeconds));
  const resp = await fetch(url, { headers: { accept: "application/json" } });
  if (!resp.ok) {
    const body = await resp.text().catch(() => "");
    throw new Error("Vector wait failed (" + resp.status + "): " + body.slice(0, 300));
  }
  return await resp.json();
}

async function fetchVectorItemHttp(vectorUrl, itemId) {
  try {
    const url = vectorUrl.replace(/\/+$/, "") + "/api/items/" + encodeURIComponent(itemId);
    const resp = await fetch(url, {
      headers: { accept: "application/json" },
      signal: AbortSignal.timeout(3000),
    });
    if (!resp.ok) return null;
    const data = await resp.json();
    return data?.item && typeof data.item === "object" ? data.item : data;
  } catch {
    return null;
  }
}

async function recordVectorItemHttp(vectorUrl, item) {
  try {
    const url = vectorUrl.replace(/\/+$/, "") + "/api/items";
    const resp = await fetch(url, {
      method: "POST",
      headers: { "content-type": "application/json", accept: "application/json" },
      body: JSON.stringify(item),
      signal: AbortSignal.timeout(5000),
    });
    if (!resp.ok) {
      const body = await resp.text().catch(() => "");
      return { ok: false, status: resp.status, error: body.slice(0, 300) };
    }
    const data = await resp.json().catch(() => ({}));
    return { ok: true, itemId: data?.item?.id ?? data?.id ?? null };
  } catch (err) {
    return { ok: false, error: err instanceof Error ? err.message : String(err) };
  }
}

function modelSpec(spec) {
  if (!spec?.model) return {};
  const opts = Array.isArray(spec.options)
    ? spec.options
    : spec.options && typeof spec.options === "object"
      ? Object.entries(spec.options).map(([id, value]) => ({ id, value }))
      : undefined;
  return {
    model: {
      ...(spec.instanceId ? { instanceId: spec.instanceId } : {}),
      model: spec.model,
      ...(opts?.length ? { options: opts } : {}),
    },
  };
}

function deliver(cfg, label, messages, runId) {
  return Effect.gen(function* () {
    let delivered = 0;
    let outboxed = 0;
    for (const [i, msg] of messages.entries()) {
      if (msg.thread === cfg.governor)
        return yield* Effect.fail("Governance is audit-only");
      const key = "delivery/" + runId + "/" + label + "/" + i;
      const claim = yield* step(
        label + "-" + i + "-claim",
        json,
        Effect.gen(function* () {
          const record = entry(key);
          const prior = yield* store.transaction(
            Effect.gen(function* () {
              const old = Option.getOrNull(yield* record.get);
              if (!old) yield* record.set({ ...msg, status: "sending" });
              return old;
            }),
          );
          if (prior?.status === "accepted" || prior?.status === "queued_outbox")
            return { alreadySent: true, receipt: prior };
          if (prior) return yield* Effect.fail("Reconcile uncertain delivery at " + prefix + key);
          return { alreadySent: false };
        }),
      );
      if (claim.alreadySent) {
        if (claim.receipt?.status === "queued_outbox") outboxed += 1;
        else delivered += 1;
        continue;
      }

      let receipt;
      const currentCfg = yield* Effect.try(liveConfig);
      const isMaster = isMasterDestination(cfg, msg) || isMasterDestination(currentCfg, msg);
      if (isMaster && currentCfg.vector?.enabled && !currentCfg.vector.fallbackToMaster) {
        return yield* Effect.fail(
          "Coordinator workflow refuses Master delivery when Vector is enabled without fallbackToMaster",
        );
      }
      const targetThread = isMaster ? currentCfg.master.thread : msg.thread;
      const targetEnv = normalizeEnvironment(
        isMaster ? currentCfg.master.environment : msg.environment,
        currentCfg.environment,
      );
      const targetMsg = {
        ...msg,
        thread: targetThread,
        ...(targetEnv ? { environment: targetEnv } : {}),
      };
      const relaySpec = currentCfg.relayModel ?? currentCfg.decisionModel;
      const clientRequestId = msg.clientRequestId || "coord-" + runId + "-" + label + "-" + i;
      if (targetEnv && isMaster) {
        const sent = yield* agent("relay-" + label + "-" + i, {
          project: currentCfg.project,
          ...modelSpec(relaySpec),
          runtimeMode: "full-access",
          timeout: relaySpec?.timeout ?? "5 minutes",
          brief:
            "Call t3_thread_send once with the exact parameters below, then call t3_submit_output with the result. Do nothing else.\n" +
            JSON.stringify({
              environmentId: targetEnv,
              threadId: targetThread,
              mode: "auto",
              clientRequestId,
              message: msg.text,
            }),
          returns: Schema.Struct({
            delivered: Schema.Boolean,
            messageId: Schema.optionalKey(Schema.String),
            error: Schema.optionalKey(Schema.String),
          }),
        });
        if (sent.value.delivered) {
          receipt = {
            ...targetMsg,
            status: "accepted",
            delivery: "linked",
            messageId: sent.value.messageId ?? null,
          };
          delivered += 1;
        } else {
          receipt = yield* step(
            label + "-" + i + "-outbox",
            json,
            store.transaction(
              Effect.gen(function* () {
                const item = makeOutboxItem(
                  runId,
                  label,
                  i,
                  targetMsg,
                  sent.value.error,
                  Date.now(),
                );
                yield* entry(outboxKey(item.id)).set(item);
                return {
                  ...targetMsg,
                  status: "queued_outbox",
                  delivery: "outbox",
                  outboxId: item.id,
                  lastError: item.lastError,
                };
              }),
            ),
          );
          outboxed += 1;
        }
      } else if (targetEnv) {
        const MAX_RELAY_ATTEMPTS = 10;
        for (let attempt = 0; attempt < MAX_RELAY_ATTEMPTS; attempt++) {
          const stepName =
            attempt === 0
              ? "relay-" + label + "-" + i
              : "relay-" + label + "-" + i + "-r" + attempt;
          const sent = yield* agent(stepName, {
            project: cfg.project,
            ...modelSpec(relaySpec),
            runtimeMode: "full-access",
            timeout: relaySpec?.timeout ?? "5 minutes",
            brief:
              "Call t3_thread_send once with the exact parameters below, then call t3_submit_output with the result. Do nothing else.\n" +
              JSON.stringify({
                environmentId: targetEnv,
                threadId: msg.thread,
                mode: "auto",
                clientRequestId,
                message: msg.text,
              }),
            returns: Schema.Struct({
              delivered: Schema.Boolean,
              messageId: Schema.optionalKey(Schema.String),
              error: Schema.optionalKey(Schema.String),
            }),
          });
          if (sent.value.delivered) {
            receipt = {
              ...msg,
              status: "accepted",
              delivery: "linked",
              messageId: sent.value.messageId ?? null,
            };
            delivered += 1;
            break;
          }
          const rec = Option.getOrNull(yield* entry(key).get);
          const pausedThrough = typeof rec?.failedAttempt === "number" ? rec.failedAttempt : -1;
          if (pausedThrough >= attempt && attempt + 1 < MAX_RELAY_ATTEMPTS) continue;
          yield* entry(key).set({
            ...msg,
            status: "sending",
            failedAttempt: attempt,
            lastError: sent.value.error ?? "Linked delivery failed",
          });
          return yield* Effect.fail(sent.value.error || "Linked delivery failed");
        }
      } else {
        const cliSent = yield* step(
          "send-" + label + "-" + i + "-cli",
          json,
          Effect.tryPromise(async () => {
            const { stdout } = await runCli(
              currentCfg.cli || process.env.T3CODE_CLI_PATH || "t3",
              ["thread", "send", "--json", targetThread, msg.text],
              { timeout: 30000 },
            );
            try {
              return JSON.parse(stdout);
            } catch {
              return { stdout: stdout.slice(0, 300) };
            }
          }),
        );
        receipt = {
          ...targetMsg,
          status: "accepted",
          delivery: cliSent?.delivery ?? "cli",
          messageId: cliSent?.messageId ?? null,
        };
        delivered += 1;
      }

      yield* step(
        label + "-" + i + "-record",
        json,
        Effect.gen(function* () {
          yield* entry(key).set(receipt);
          return receipt;
        }),
      );
    }
    return { delivered, outboxed };
  });
}

function launchThread(cfg, launch, runId) {
  return Effect.gen(function* () {
    const launchEnv = normalizeEnvironment(launch.environment, cfg.environment);
    const lm = cfg.launchModel?.model ? cfg.launchModel : null;
    if (launchEnv) {
      const started = yield* agent("launch-" + launch.puppetName, {
        project: cfg.project,
        ...modelSpec(cfg.decisionModel),
        runtimeMode: "full-access",
        timeout: "5 minutes",
        brief:
          "Call t3_thread_launch once with the exact parameters below, then call t3_submit_output with the created threadId. Do nothing else.\n" +
          JSON.stringify({
            environmentId: launchEnv,
            project: launch.project,
            title: launch.title,
            message: launch.prompt,
            ...(lm
              ? {
                  modelSelection: {
                    ...(lm.instanceId ? { instanceId: lm.instanceId } : {}),
                    model: lm.model,
                    ...(lm.options ? { options: lm.options } : {}),
                  },
                }
              : {}),
            ...(launch.worktree
              ? {
                  workspaceStrategy: {
                    type: "worktree",
                    baseRef: launch.worktree,
                    startFromOrigin: true,
                    ...(launch.branch ? { branch: launch.branch } : {}),
                  },
                }
              : {}),
          }),
        returns: Schema.Struct({
          threadId: Schema.String,
        }),
      });
      return started.value.threadId;
    }

    const created = yield* step(
      "launch-" + launch.puppetName,
      json,
      Effect.tryPromise(async () => {
        const modelArgs = [];
        if (lm?.model) {
          if (lm.instanceId) modelArgs.push("--provider", lm.instanceId);
          modelArgs.push("--model", lm.model);
          if (lm.options && typeof lm.options === "object") {
            const entries = Array.isArray(lm.options)
              ? lm.options.map((o) => [o.id, o.value])
              : Object.entries(lm.options);
            for (const [k, v] of entries) {
              if (k && v !== undefined && v !== null) modelArgs.push("--option", `${k}=${v}`);
            }
          }
        }
        const args = [
          "thread",
          "start",
          "--json",
          "--title",
          launch.title,
          ...modelArgs,
          ...(launch.worktree ? ["--worktree", launch.worktree] : []),
          ...(launch.branch ? ["--branch", launch.branch] : []),
          launch.project,
          launch.prompt,
        ];
        const { stdout } = await runCli(
          cfg.cli || process.env.T3CODE_CLI_PATH || "t3",
          args,
          { timeout: 30000 },
        );
        const parsed = JSON.parse(stdout);
        const threadId = parsed.threadId || parsed.id;
        if (!threadId) throw new Error("Missing threadId from t3 thread start");
        return { threadId };
      }),
    );
    return created.threadId;
  });
}

const optStr = Schema.optionalKey(Schema.String);
const optNullableStr = Schema.optionalKey(Schema.Union([Schema.String, Schema.Null]));
const optBool = Schema.optionalKey(Schema.Boolean);
const optStrArr = Schema.optionalKey(Schema.Array(Schema.String));

const incomingSchema = Schema.Struct({
  from: Schema.String,
  fromThread: optStr,
  fromEnvironment: optStr,
  message: Schema.String,
  pr: Schema.optionalKey(
    Schema.Struct({
      url: Schema.String,
      head: optStr,
      base: optStr,
      project: optStr,
      requirements: optStr,
    }),
  ),
});

const directDeliverySchema = Schema.Struct({
  thread: Schema.String,
  environment: optNullableStr,
  label: optStr,
  text: optStr,
  status: Schema.Literals(["accepted", "failed"]),
  delivery: optStr,
  messageId: optStr,
  error: optStr,
});

const DIRECT_SEND_ACTIONS = new Set([
  "enforce_rule",
  "escalate_master",
  "route_work",
  "scout_alert",
  "deployment_watch",
]);

const decisionSchema = Schema.Struct({
  action: Schema.Literals([
    "enforce_rule",
    "escalate_master",
    "route_work",
    "launch_thread",
    "scout_alert",
    "deployment_watch",
    "update_puppet",
    "noop",
  ]),
  directive: optStr,
  ruleId: optStr,
  summary: optStr,
  reason: optStr,
  priority: optStr,
  severity: optStr,
  notifyMaster: optBool,
  targetPuppet: optStr,
  targetThread: optStr,
  targetEnvironment: optNullableStr,
  puppetName: optStr,
  role: optStr,
  ephemeral: optBool,
  topics: optStrArr,
  project: optStr,
  environment: optNullableStr,
  title: optStr,
  prompt: optStr,
  worktree: optStr,
  branch: optStr,
  notes: optStr,
  prUrl: optStr,
  head: optStr,
  base: optStr,
  requirements: optStr,
  requesterThread: optStr,
  requesterEnvironment: optNullableStr,
  op: Schema.optionalKey(Schema.Literals(["upsert", "park", "unpark", "remove"])),
  thread: optStr,
  vectorItemId: optStr,
  waitForDecision: optBool,
  deliveries: Schema.optionalKey(Schema.Array(directDeliverySchema)),
});

const mainWorkflow = workflow(
  name,
  {
    version: 4,
    payload: incomingSchema,
    resumeAfter: ["30 seconds", "2 minutes"],
  },
  Effect.fn(function* (incoming, run) {
    const loaded = yield* step(
      "load",
      json,
      Effect.gen(function* () {
        const cfg = yield* Effect.try(liveConfig);
        const state = normalizeState(Option.getOrNull(yield* stateEntry.get) ?? emptyState());
        const routing = yield* Effect.try(() => readRoutingMarkdown(cfg));
        const rules = yield* Effect.try(() => readRulesMarkdown(cfg));
        return { cfg, state, routing, rules };
      }),
    );

    const { cfg, state, routing, rules } = loaded;
    const routingText = routing?.text ?? "";
    const routingPath = routing?.path ?? "";
    const rulesText = typeof rules?.text === "string" ? rules.text : readRulesMarkdown(cfg).text;
    const decideLimit =
      Number.isInteger(cfg.decisionModel?.limit) && cfg.decisionModel.limit > 0
        ? cfg.decisionModel.limit
        : 4;
    const decideTimeout =
      cfg.decisionModel?.timeout && cfg.decisionModel.timeout !== "2 minutes"
        ? cfg.decisionModel.timeout
        : "8 minutes";
    const decideBrief = buildDecisionPrompt(
      cfg,
      state,
      incoming,
      routingText,
      routingPath,
      rulesText,
      run.id,
    );
    const primaryDecide = agent("decide", {
      project: cfg.project,
      ...modelSpec(cfg.decisionModel),
      runtimeMode: "full-access",
      timeout: decideTimeout,
      brief: decideBrief,
      returns: decisionSchema,
    });
    const decideEffect = cfg.fallbackDecisionModel
      ? Effect.catch(primaryDecide, () =>
          agent("decide-fallback", {
            project: cfg.project,
            ...modelSpec(cfg.fallbackDecisionModel),
            runtimeMode: "full-access",
            timeout: cfg.fallbackDecisionModel.timeout ?? decideTimeout,
            brief: decideBrief,
            returns: decisionSchema,
          }),
        )
      : Effect.catch(primaryDecide, () =>
          agent("decide-retry", {
            project: cfg.project,
            ...modelSpec(cfg.decisionModel),
            runtimeMode: "full-access",
            timeout: decideTimeout,
            brief: decideBrief,
            returns: decisionSchema,
          }),
        );
    const decision = yield* within(name + "-deciders", { limit: decideLimit }, decideEffect);

    const directDeliveries = decision.value.deliveries;
    const hasDirectDeliveries =
      DIRECT_SEND_ACTIONS.has(decision.value.action) &&
      Array.isArray(directDeliveries) &&
      directDeliveries.length > 0;
    const vectorItemId =
      cfg.vector?.enabled &&
      typeof decision.value.vectorItemId === "string" &&
      decision.value.vectorItemId.trim()
        ? decision.value.vectorItemId.trim()
        : null;

    if (hasDirectDeliveries || vectorItemId) {
      let delivered = 0;
      let outboxed = 0;
      if (hasDirectDeliveries) {
        const recorded = yield* step(
          "record-direct-deliveries",
          json,
          Effect.gen(function* () {
            const currentCfg = yield* Effect.try(liveConfig);
            const hasAcceptedDelivery = directDeliveries.some((d) => d.status === "accepted");
            let recDelivered = 0;
            let recOutboxed = 0;
            const retryMessages = [];
            for (const [i, d] of directDeliveries.entries()) {
              const key = "delivery/" + run.id + "/" + decision.value.action + "/" + i;
              const env = normalizeEnvironment(d.environment, currentCfg.environment);
              const isMaster =
                isMasterDestination(cfg, d) || isMasterDestination(currentCfg, d);
              if (isMaster && currentCfg.vector?.enabled && !currentCfg.vector.fallbackToMaster) {
                continue;
              }
              const targetThread = isMaster && currentCfg.master ? currentCfg.master.thread : d.thread;
              const targetEnv = normalizeEnvironment(
                isMaster && currentCfg.master ? currentCfg.master.environment : env,
                currentCfg.environment,
              );
              const text = d.text || decision.value.summary || incoming.message;
              const label = d.label || decision.value.action;
              if (d.status === "accepted") {
                yield* entry(key).set({
                  thread: targetThread,
                  ...(targetEnv ? { environment: targetEnv } : {}),
                  label,
                  text,
                  status: "accepted",
                  delivery: d.delivery ?? "auto",
                  messageId: d.messageId ?? null,
                });
                recDelivered += 1;
              } else if (isMaster && targetEnv) {
                const outboxItem = makeOutboxItem(
                  run.id,
                  decision.value.action,
                  i,
                  { thread: targetThread, environment: targetEnv, text },
                  d.error || "Direct Master delivery failed",
                  Date.now(),
                );
                yield* entry(outboxKey(outboxItem.id)).set(outboxItem);
                yield* entry(key).set({
                  thread: targetThread,
                  environment: targetEnv,
                  label,
                  text,
                  status: "queued_outbox",
                  delivery: "outbox",
                  outboxId: outboxItem.id,
                  lastError: outboxItem.lastError,
                });
                recOutboxed += 1;
              } else if (shouldRetryFailedDirectDelivery(d, hasAcceptedDelivery)) {
                retryMessages.push({
                  thread: targetThread,
                  ...(targetEnv ? { environment: targetEnv } : {}),
                  label,
                  text,
                  clientRequestId: "coord-" + run.id + "-" + i,
                });
              } else {
                yield* entry(key).set({
                  thread: targetThread,
                  ...(targetEnv ? { environment: targetEnv } : {}),
                  label,
                  text,
                  status: "failed_skipped",
                  lastError: d.error || "Skipped non-retryable or superseded direct delivery failure",
                });
              }
            }
            return { delivered: recDelivered, outboxed: recOutboxed, retryMessages };
          }),
        );
        delivered += recorded.delivered;
        outboxed += recorded.outboxed;
        if (recorded.retryMessages.length > 0) {
          const retried = yield* deliver(
            cfg,
            decision.value.action + "-retry",
            recorded.retryMessages,
            run.id,
          );
          delivered += retried.delivered;
          outboxed += retried.outboxed;
        }
      }

      if (
        vectorItemId &&
        vectorItemId.startsWith("dec_") &&
        decision.value.waitForDecision !== false
      ) {
        const senderPuppet = state.puppets?.[incoming.from];
        const requesterThread =
          decision.value.requesterThread || incoming.fromThread || senderPuppet?.thread || null;
        const requesterEnv = normalizeEnvironment(
          decision.value.requesterEnvironment ??
            incoming.fromEnvironment ??
            senderPuppet?.environment,
          cfg.environment,
        );
        if (cfg.vector.waitMode !== "poll") {
          const waited = yield* wait("vector-decision", {
            returns: Schema.Json,
            channel: "vector:" + vectorItemId,
            timeout: cfg.vector.waitTimeout ?? "7 days",
          });
          if (Option.isSome(waited)) {
            const parsed = waited.value || {};
            const resAction = String(parsed.action || "resolved");
            const fallbackTitle = decision.value.title || decision.value.summary || vectorItemId;
            const enrichedTitle =
              parsed.title && parsed.title !== vectorItemId ? parsed.title : fallbackTitle;
            const text =
              typeof parsed.text === "string" &&
              parsed.text.trim() &&
              parsed.title &&
              parsed.title !== vectorItemId
                ? parsed.text.trim()
                : formatVectorResolution({ id: vectorItemId, title: enrichedTitle }, parsed);
            if (requesterThread && requesterThread !== cfg.governor) {
              const routed = yield* deliver(
                cfg,
                "vector-decision",
                [
                  {
                    thread: requesterThread,
                    ...(requesterEnv ? { environment: requesterEnv } : {}),
                    label: "vector-decision",
                    text,
                  },
                ],
                run.id,
              );
              delivered += routed.delivered;
              outboxed += routed.outboxed;
            }
            return {
              status: "decision_resolved",
              action: decision.value.action,
              itemId: vectorItemId,
              resolutionAction: resAction,
              delivered,
              outboxed,
            };
          }
          return {
            status: "decision_wait_timeout",
            action: decision.value.action,
            itemId: vectorItemId,
            delivered,
            outboxed,
          };
        }

        const maxPolls = cfg.vector.maxWaitPolls ?? 360;
        const timeoutSec = cfg.vector.waitTimeoutSeconds ?? 50;
        let resolvedItem = null;
        for (let poll = 0; poll < maxPolls; poll++) {
          const res = yield* step(
            "vector-wait-" + poll,
            json,
            Effect.tryPromise(() =>
              waitForVectorDecisionHttp(cfg.vector.url, vectorItemId, timeoutSec),
            ),
          );
          if (!res?.timedOut && isVectorDecisionTerminal(res?.item)) {
            resolvedItem = res.item;
            break;
          }
        }
        if (resolvedItem) {
          const resolution = resolvedItem.latestResolution ?? null;
          const resAction = String(resolution?.action || resolvedItem.status || "resolved");
          if (requesterThread && requesterThread !== cfg.governor) {
            const text = formatVectorResolution(resolvedItem, resolution);
            const routed = yield* deliver(
              cfg,
              "vector-decision",
              [
                {
                  thread: requesterThread,
                  ...(requesterEnv ? { environment: requesterEnv } : {}),
                  label: "vector-decision",
                  text,
                },
              ],
              run.id,
            );
            delivered += routed.delivered;
            outboxed += routed.outboxed;
          }
          return {
            status: "decision_resolved",
            action: decision.value.action,
            itemId: vectorItemId,
            resolutionAction: resAction,
            delivered,
            outboxed,
          };
        }
        return {
          status: "decision_wait_timeout",
          action: decision.value.action,
          itemId: vectorItemId,
          delivered,
          outboxed,
        };
      }

      if (vectorItemId && !hasDirectDeliveries) {
        return {
          status: "recorded_vector",
          action: decision.value.action,
          itemId: vectorItemId,
          delivered,
          outboxed,
        };
      }

      return {
        status: outboxed > 0 && delivered === 0 ? "outboxed" : "delivered",
        action: decision.value.action,
        delivered,
        outboxed,
      };
    }

    const plan = yield* step(
      "plan",
      json,
      Effect.try(() => planExecution(cfg, state, incoming, decision.value)),
    );

    if (plan.kind === "noop") {
      return { status: "noop", reason: plan.reason };
    }

    if (plan.kind === "update_puppet") {
      const updated = yield* step(
        "mutate",
        json,
        store.transaction(
          Effect.gen(function* () {
            const cur = normalizeState(Option.getOrNull(yield* stateEntry.get) ?? emptyState());
            const res = yield* Effect.try(() => mutateState(cfg, cur, plan.mutation, Date.now()));
            if (res.changed) yield* stateEntry.set(res.state);
            return { revision: res.state.revision, changed: res.changed };
          }),
        ),
      );
      return { status: "updated", ...updated };
    }

    if (plan.kind === "launch_thread") {
      const threadId = yield* launchThread(cfg, plan.launch, run.id);
      const updated = yield* step(
        "register-launched",
        json,
        store.transaction(
          Effect.gen(function* () {
            const cur = normalizeState(Option.getOrNull(yield* stateEntry.get) ?? emptyState());
            const res = yield* Effect.try(() =>
              mutateState(
                cfg,
                cur,
                {
                  kind: "upsert_puppet",
                  name: plan.launch.puppetName,
                  thread: threadId,
                  environment: plan.launch.environment,
                  role: plan.launch.role,
                  topics: plan.launch.topics,
                  project: plan.launch.project,
                  notes: plan.launch.notes,
                },
                Date.now(),
              ),
            );
            yield* stateEntry.set(res.state);
            return { revision: res.state.revision, threadId };
          }),
        ),
      );
      const launchNotif = buildLaunchNotification(cfg, plan.launch, threadId);
      if (launchNotif.kind === "vector_update") {
        const recorded = yield* step(
          "notify-launched-vector",
          json,
          Effect.promise(() => recordVectorItemHttp(cfg.vector.url, launchNotif.item)),
        );
        return {
          status: "launched",
          puppet: plan.launch.puppetName,
          ...updated,
          ...(recorded?.itemId ? { vectorItemId: recorded.itemId } : {}),
        };
      }
      if (launchNotif.kind === "master_delivery") {
        yield* deliver(cfg, "launched", [launchNotif.message], run.id);
      }
      return { status: "launched", puppet: plan.launch.puppetName, ...updated };
    }

    const counts = yield* deliver(cfg, plan.kind, plan.deliveries, run.id);
    return { status: plan.kind, delivered: counts.delivered, outboxed: counts.outboxed };
  }),
);

workflow(
  name + "-state",
  {
    version: 1,
    payload: Schema.Struct({
      kind: Schema.Literals([
        "upsert_puppet",
        "remove_puppet",
        "park_puppet",
        "unpark_puppet",
        "add_rule",
        "remove_rule",
        "set_rules",
      ]),
      name: optStr,
      thread: optStr,
      environment: Schema.optionalKey(Schema.Union([Schema.String, Schema.Null])),
      role: optStr,
      topics: optStrArr,
      project: optStr,
      status: optStr,
      notes: optStr,
      id: optStr,
      match: optStr,
      target: optStr,
      severity: optStr,
      priority: Schema.optionalKey(Schema.Number),
      rules: Schema.optionalKey(Schema.Json),
    }),
    resumeAfter: [],
  },
  Effect.fn(function* (op) {
    return yield* step(
      "mutate",
      json,
      store.transaction(
        Effect.gen(function* () {
          const cfg = yield* Effect.try(liveConfig);
          const cur = normalizeState(Option.getOrNull(yield* stateEntry.get) ?? emptyState());
          const res = yield* Effect.try(() => mutateState(cfg, cur, op, Date.now()));
          if (res.changed) yield* stateEntry.set(res.state);
          return {
            status: res.changed ? "updated" : "unchanged",
            revision: res.state.revision,
          };
        }),
      ),
    );
  }),
);

workflow(
  name + "-outbox-flush",
  {
    version: 1,
    payload: Schema.Struct({
      ids: Schema.Array(Schema.String),
    }),
    resumeAfter: [],
  },
  Effect.fn(function* (input) {
    const loaded = yield* step(
      "load-batch",
      json,
      Effect.gen(function* () {
        const cfg = yield* Effect.try(liveConfig);
        const pending = [];
        for (const id of input.ids) {
          const key = yield* Effect.try(() => outboxKey(id));
          const item = Option.getOrNull(yield* entry(key).get);
          if (!item || item.status !== "pending") continue;
          const targetThread = cfg.master.thread || item.thread;
          const targetEnv = normalizeEnvironment(
            cfg.master.environment ?? item.environment,
            cfg.environment,
          );
          if (!targetEnv) continue;
          pending.push({
            id,
            item,
            environmentId: targetEnv,
            threadId: targetThread,
            clientRequestId: item.clientRequestId,
            message: item.text,
          });
        }
        return { cfg, pending };
      }),
    );

    const { cfg, pending } = loaded;
    if (!pending.length) {
      return { status: "flushed", flushed: 0, failed: 0 };
    }

    const relaySpec = cfg.relayModel ?? cfg.decisionModel;
    const batch = yield* agent("flush-batch", {
      project: cfg.project,
      ...modelSpec(relaySpec),
      runtimeMode: "full-access",
      timeout: relaySpec?.timeout ?? "5 minutes",
      brief:
        "For each item below, call t3_thread_send once with exact parameters { environmentId, threadId, mode: \"auto\", clientRequestId, message }. Then call t3_submit_output with results for every item id. Do nothing else.\n" +
        JSON.stringify(
          pending.map((p) => ({
            id: p.id,
            environmentId: p.environmentId,
            threadId: p.threadId,
            mode: "auto",
            clientRequestId: p.clientRequestId,
            message: p.message,
          })),
        ),
      returns: Schema.Struct({
        results: Schema.Array(
          Schema.Struct({
            id: Schema.String,
            delivered: Schema.Boolean,
            messageId: Schema.optionalKey(Schema.String),
            error: Schema.optionalKey(Schema.String),
          }),
        ),
      }),
    });

    const summary = yield* step(
      "apply-results",
      json,
      Effect.gen(function* () {
        const byId = new Map(batch.value.results.map((r) => [r.id, r]));
        let flushed = 0;
        let failed = 0;
        for (const p of pending) {
          const res = byId.get(p.id);
          if (res?.delivered) {
            yield* entry(outboxKey(p.id)).set({
              ...p.item,
              status: "acked",
              ackedAt: Date.now(),
              messageId: res.messageId ?? null,
            });
            flushed += 1;
          } else {
            yield* entry(outboxKey(p.id)).set({
              ...p.item,
              lastError: String(res?.error || "Flush delivery failed").slice(0, 500),
              lastAttemptAt: Date.now(),
            });
            failed += 1;
          }
        }
        return { flushed, failed };
      }),
    );

    return {
      status: summary.failed === 0 ? "flushed" : "partial",
      flushed: summary.flushed,
      failed: summary.failed,
    };
  }),
);

workflow(
  name + "-vector-webhook",
  {
    version: 1,
    payload: WebhookRequest,
    triggers: [webhook("vector")],
    resumeAfter: ["30 seconds"],
  },
  Effect.fn(function* (req, run) {
    const cfg = yield* step("load-vector-webhook-cfg", json, Effect.try(liveConfig));
    const parsed = yield* step(
      "parse-vector-webhook",
      json,
      Effect.tryPromise(async () => {
        const body = req?.body ? JSON.parse(req.body) : {};
        const headerEvent =
          req?.headers && typeof req.headers === "object"
            ? String(req.headers["x-vector-event"] || "").trim()
            : "";
        const eventType = String(body?.eventType || body?.event || body?.type || headerEvent || "").trim();
        if (eventType === "alert.updated") {
          return {
            kind: "alert",
            alert: buildVectorAlertIntakePayload(
              { ...body, eventType: "alert.updated" },
              "vector-alert-" + run.id,
            ),
          };
        }
        if (eventType === "decision.created") {
          const initialCreated = buildVectorDecisionCreatedPayload({
            ...body,
            eventType: "decision.created",
          });
          if (
            initialCreated.route &&
            initialCreated.itemId &&
            cfg.vector?.enabled &&
            (!initialCreated.requesterThread || initialCreated.title === initialCreated.itemId)
          ) {
            const item = await fetchVectorItemHttp(cfg.vector.url, initialCreated.itemId);
            if (item) {
              return {
                kind: "decision_created",
                created: buildVectorDecisionCreatedPayload({
                  eventType: "decision.created",
                  itemId: initialCreated.itemId,
                  item,
                }),
              };
            }
          }
          return { kind: "decision_created", created: initialCreated };
        }
        const initial = buildVectorWebhookDecisionMessage(body);
        if (
          initial.itemId &&
          cfg.vector?.enabled &&
          (!initial.requesterThread || !initial.title || initial.title === initial.itemId)
        ) {
          const item = await fetchVectorItemHttp(cfg.vector.url, initial.itemId);
          if (item) {
            return {
              kind: "decision",
              decision: buildVectorWebhookDecisionMessage({
                event: initial.event,
                itemId: initial.itemId,
                item,
                resolution: {
                  action: initial.action,
                  optionId: initial.optionId,
                  ...(initial.answer ? { answer: initial.answer } : {}),
                  note: initial.note || item?.latestResolution?.note || "",
                  ...(item?.latestResolution || {}),
                },
              }),
            };
          }
        }
        return { kind: "decision", decision: initial };
      }),
    );
    if (parsed.kind === "alert") {
      const alert = parsed.alert;
      if (!alert?.route) {
        return yield* skip(String(alert?.reason || "ignored vector alert event"));
      }
      const started = yield* step(
        "start-main-from-alert",
        json,
        start(mainWorkflow, alert.incoming, { key: alert.key }),
      );
      return {
        status: "routed_alert",
        itemId: alert.itemId,
        alertStatus: alert.status,
        severity: alert.severity,
        key: alert.key,
        started,
      };
    }
    if (parsed.kind === "decision_created") {
      const created = parsed.created;
      if (!created?.route) {
        return yield* skip(String(created?.reason || "ignored vector decision.created event"));
      }
      if (!cfg.advisor?.thread || cfg.advisor.thread === cfg.governor) {
        return yield* skip("no decision advisor configured for decision.created");
      }
      const counts = yield* deliver(
        cfg,
        "vector-webhook-decision-created",
        [
          {
            thread: cfg.advisor.thread,
            ...(cfg.advisor.environment ? { environment: cfg.advisor.environment } : {}),
            label: "advisor-triage",
            text: created.text,
          },
        ],
        run.id,
      );
      return {
        status: "routed_to_advisor",
        itemId: created.itemId,
        delivered: counts.delivered,
        outboxed: counts.outboxed,
      };
    }
    const dec = parsed.decision ?? parsed;
    if (!dec.itemId || (dec.event && dec.event !== "decision.resolved")) {
      return yield* skip("ignored non-decision webhook: " + String(dec.event || "unknown"));
    }
    const sigStatus = yield* step(
      "signal-vector-decision",
      json,
      signal({ workflow: name, channel: "vector:" + dec.itemId }, dec, {
        id: "vector-res-" + dec.itemId,
      }),
    );
    let resolvedRequester = null;
    let directCounts = null;
    if (sigStatus === "buffered" && (dec.requesterThread || dec.source)) {
      resolvedRequester = yield* step(
        "resolve-vector-requester",
        json,
        Effect.gen(function* () {
          const st = normalizeState(Option.getOrNull(yield* stateEntry.get) ?? emptyState());
          return resolveRequesterDestination(
            cfg,
            st,
            dec.requesterThread,
            dec.requesterEnvironment,
            dec.source,
          );
        }),
      );
      if (resolvedRequester?.thread && resolvedRequester.thread !== cfg.governor) {
        directCounts = yield* deliver(
          cfg,
          "vector-webhook",
          [
            {
              thread: resolvedRequester.thread,
              ...(resolvedRequester.environment ? { environment: resolvedRequester.environment } : {}),
              label: "vector-webhook",
              text: dec.text,
            },
          ],
          run.id,
        );
      }
    }
    let advisorNotified = false;
    const resolvedByAdvisor = dec.resolvedBy === "decision-advisor";
    const isHeldDeferral = dec.action === "held";
    if (
      cfg.advisor?.thread &&
      cfg.advisor.thread !== cfg.governor &&
      !resolvedByAdvisor &&
      !isHeldDeferral &&
      !(resolvedRequester && isAdvisorDestination(cfg, resolvedRequester))
    ) {
      const learnCounts = yield* deliver(
        cfg,
        "vector-webhook-advisor-learn",
        [
          {
            thread: cfg.advisor.thread,
            ...(cfg.advisor.environment ? { environment: cfg.advisor.environment } : {}),
            label: "advisor-learn",
            text: buildAdvisorLearningMessage(dec),
          },
        ],
        run.id,
      );
      advisorNotified = learnCounts.delivered > 0;
    }
    if (directCounts) {
      return {
        status: "delivered_direct",
        delivery: sigStatus,
        itemId: dec.itemId,
        action: dec.action,
        delivered: directCounts.delivered,
        outboxed: directCounts.outboxed,
        advisorNotified,
      };
    }
    return {
      status: "signaled",
      delivery: sigStatus,
      itemId: dec.itemId,
      action: dec.action,
      advisorNotified,
    };
  }),
);

workflow(
  name + "-intake",
  {
    version: 1,
    payload: WebhookRequest,
    triggers: [webhook("intake")],
    resumeAfter: ["30 seconds"],
  },
  Effect.fn(function* (req, run) {
    const parsed = yield* step(
      "parse-intake",
      json,
      Effect.sync(() => {
        let body = {};
        try {
          body = req?.body ? JSON.parse(req.body) : {};
        } catch {
          return { valid: false, reason: "invalid intake JSON body" };
        }
        if (!body || typeof body !== "object") {
          return { valid: false, reason: "invalid intake payload" };
        }
        const message = typeof body.message === "string" ? body.message.trim() : "";
        if (!message) {
          return { valid: false, reason: "ignored empty intake message" };
        }
        const fromThread =
          typeof body.fromThread === "string" && body.fromThread.trim()
            ? body.fromThread.trim()
            : undefined;
        const fromEnvironment =
          typeof body.fromEnvironment === "string" && body.fromEnvironment.trim()
            ? body.fromEnvironment.trim()
            : undefined;
        const from =
          typeof body.from === "string" && body.from.trim()
            ? body.from.trim()
            : fromThread || "remote";
        const incoming: Record<string, unknown> = { from, message };
        if (fromThread) incoming.fromThread = fromThread;
        if (fromEnvironment) incoming.fromEnvironment = fromEnvironment;
        if (body.pr && typeof body.pr === "object" && typeof body.pr.url === "string" && body.pr.url.trim()) {
          const pr: Record<string, string> = { url: body.pr.url.trim() };
          for (const field of ["head", "base", "project", "requirements"]) {
            if (typeof body.pr[field] === "string" && body.pr[field].trim()) {
              pr[field] = body.pr[field].trim();
            }
          }
          incoming.pr = pr;
        }
        const headers = req?.headers && typeof req.headers === "object" ? req.headers : {};
        const headerKey =
          typeof headers["idempotency-key"] === "string" && headers["idempotency-key"].trim()
            ? headers["idempotency-key"].trim()
            : undefined;
        const key =
          typeof body.key === "string" && body.key.trim()
            ? body.key.trim()
            : headerKey || "intake-" + run.id;
        return { valid: true, incoming, key };
      }),
    );
    if (!parsed.valid) {
      return yield* skip(String(parsed.reason || "ignored invalid intake payload"));
    }
    const started = yield* step(
      "start-main",
      json,
      start(mainWorkflow, parsed.incoming, { key: parsed.key }),
    );
    return { status: "started", key: parsed.key, started };
  }),
);
