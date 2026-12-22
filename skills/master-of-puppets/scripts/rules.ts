#!/usr/bin/env node
// Slim Markdown rulebook CLI for master-of-puppets ($MOP_STATE_DIR/rules/{FLEET,machine}.md).
import { execFileSync } from "node:child_process";
import {
  existsSync,
  mkdirSync,
  readFileSync,
  realpathSync,
  renameSync,
  unlinkSync,
  writeFileSync,
} from "node:fs";
import { homedir } from "node:os";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { resolveStateDir } from "./memory.ts";

export type RuleScope = "fleet" | "machine";

export interface RuleEntry {
  scope: RuleScope;
  id: string;
  title: string;
  status: string;
  applies: string;
  updated: string;
  by: string;
  body: string;
}

export function rulebookPath(scope: RuleScope, stateDir: string = resolveStateDir()): string {
  return join(stateDir, "rules", scope === "fleet" ? "FLEET.md" : "machine.md");
}

function resolveRulebookReadPath(scope: RuleScope, stateDir: string = resolveStateDir()): string {
  const canonical = rulebookPath(scope, stateDir);
  if (scope === "fleet" && !existsSync(canonical)) {
    const legacy = join(stateDir, "rules", "fleet.md");
    if (existsSync(legacy)) return legacy;
  }
  return canonical;
}

export function parseRulebook(markdown: string, scope: RuleScope): RuleEntry[] {
  const entries: RuleEntry[] = [];
  const blocks = markdown.split(/(?=^### )/m);
  for (const raw of blocks) {
    if (!raw.startsWith("### ")) continue;
    const lines = raw.split(/\r?\n/);
    const header = lines[0].slice(4).trim();
    const colon = header.indexOf(":");
    const headerId = colon >= 0 ? header.slice(0, colon).trim() : header;
    const title = colon >= 0 ? header.slice(colon + 1).trim() : header;
    const meta: Record<string, string> = {};
    const bodyLines: string[] = [];
    let inMeta = true;
    for (const line of lines.slice(1)) {
      const m = inMeta ? line.match(/^- ([a-zA-Z0-9_-]+):\s*(.*)$/) : null;
      if (m) {
        meta[m[1].toLowerCase()] = m[2].trim();
      } else {
        if (line.trim() !== "") inMeta = false;
        if (!inMeta) bodyLines.push(line);
      }
    }
    entries.push({
      scope,
      id: meta.id || headerId,
      title,
      status: (meta.status || "active").toLowerCase(),
      applies: meta.applies || "all",
      updated: meta.updated || "",
      by: meta.by || "",
      body: bodyLines.join("\n").trim(),
    });
  }
  return entries;
}

export function listRules(
  scope: RuleScope | "all" = "all",
  opts: { stateDir?: string; includeRetired?: boolean } = {},
): RuleEntry[] {
  const stateDir = opts.stateDir ?? resolveStateDir();
  const scopes: RuleScope[] = scope === "all" ? ["fleet", "machine"] : [scope];
  const out: RuleEntry[] = [];
  for (const s of scopes) {
    const p = resolveRulebookReadPath(s, stateDir);
    if (!existsSync(p)) continue;
    for (const entry of parseRulebook(readFileSync(p, "utf8"), s)) {
      if (opts.includeRetired || entry.status !== "retired") out.push(entry);
    }
  }
  return out;
}

function writeAtomic(path: string, text: string): void {
  const tmp = `${path}.${process.pid}.tmp`;
  writeFileSync(tmp, text.endsWith("\n") ? text : `${text}\n`, "utf8");
  renameSync(tmp, path);
}

export function addRule(
  rule: {
    scope: RuleScope;
    id: string;
    title: string;
    body: string;
    applies?: string;
    by?: string;
    updated?: string;
  },
  stateDir: string = resolveStateDir(),
): string {
  if (!/^[a-zA-Z0-9][a-zA-Z0-9._-]{1,80}$/.test(rule.id)) {
    throw new Error(`Invalid rule id: ${rule.id}`);
  }
  const p = rulebookPath(rule.scope, stateDir);
  const readPath = resolveRulebookReadPath(rule.scope, stateDir);
  mkdirSync(join(stateDir, "rules"), { recursive: true });
  const existing = existsSync(readPath)
    ? readFileSync(readPath, "utf8")
    : `# ${rule.scope === "fleet" ? "Fleet" : "Machine"} Rules\n`;
  if (parseRulebook(existing, rule.scope).some((r) => r.id === rule.id)) {
    throw new Error(`Rule already exists: ${rule.id}`);
  }
  const updated = rule.updated ?? new Date().toISOString().replace(/\.\d{3}Z$/, "Z");
  const block = [
    `### ${rule.id}: ${rule.title.trim()}`,
    `- id: ${rule.id}`,
    `- status: active`,
    `- applies: ${(rule.applies || "all").trim()}`,
    `- updated: ${updated}`,
    `- by: ${(rule.by || "user").trim()}`,
    "",
    rule.body.trim(),
  ].join("\n");
  writeAtomic(p, `${existing.trimEnd()}\n\n${block}\n`);
  return p;
}

export function retireRule(
  scope: RuleScope,
  id: string,
  stateDir: string = resolveStateDir(),
): boolean {
  const p = resolveRulebookReadPath(scope, stateDir);
  if (!existsSync(p)) return false;
  const text = readFileSync(p, "utf8");
  const updated = new Date().toISOString().replace(/\.\d{3}Z$/, "Z");
  let found = false;
  const blocks = text.split(/(?=^### )/m).map((block) => {
    if (!block.startsWith("### ")) return block;
    const parsed = parseRulebook(block, scope)[0];
    if (!parsed || parsed.id !== id) return block;
    found = true;
    let next = block.replace(/^- status:\s*.*$/m, "- status: retired");
    if (!/^- status:/m.test(next)) {
      next = next.replace(/^### .*$/m, (h) => `${h}\n- status: retired`);
    }
    if (/^- updated:/m.test(next)) {
      next = next.replace(/^- updated:\s*.*$/m, `- updated: ${updated}`);
    }
    return next;
  });
  if (!found) return false;
  writeAtomic(p, blocks.join(""));
  return true;
}

export function validateRules(stateDir: string = resolveStateDir()): string[] {
  const errors: string[] = [];
  const seen = new Map<string, RuleScope>();
  for (const scope of ["fleet", "machine"] as RuleScope[]) {
    const p = resolveRulebookReadPath(scope, stateDir);
    if (!existsSync(p)) continue;
    for (const r of parseRulebook(readFileSync(p, "utf8"), scope)) {
      if (!r.id) errors.push(`${scope}: rule missing id (${r.title})`);
      if (!r.body) errors.push(`${scope}/${r.id}: empty body`);
      if (r.status !== "active" && r.status !== "retired") {
        errors.push(`${scope}/${r.id}: invalid status '${r.status}'`);
      }
      if (seen.has(r.id)) {
        errors.push(`duplicate rule id '${r.id}' in ${seen.get(r.id)} and ${scope}`);
      } else {
        seen.set(r.id, scope);
      }
    }
  }
  return errors;
}

export function syncFromHost(opts: {
  host: string;
  stateDir?: string;
  remoteStateDir?: string;
  includeRouting?: boolean;
  remoteRoutingPath?: string;
  localRoutingPath?: string;
}): string[] {
  const host = opts.host.trim();
  if (!/^[a-zA-Z0-9._@-]+$/.test(host)) {
    throw new Error(`Invalid SSH host: ${host}`);
  }
  const stateDir = opts.stateDir ?? resolveStateDir();
  const remoteStateDir = opts.remoteStateDir ?? "~/.local/state/master-of-puppets";
  const synced: string[] = [];

  const pullAtomic = (remotePath: string, localPath: string): void => {
    mkdirSync(dirname(localPath), { recursive: true });
    const tmp = `${localPath}.${process.pid}.tmp`;
    try {
      execFileSync("scp", ["-q", `${host}:${remotePath}`, tmp], { stdio: "inherit" });
      renameSync(tmp, localPath);
    } catch (err) {
      if (existsSync(tmp)) {
        try {
          unlinkSync(tmp);
        } catch {}
      }
      throw err;
    }
    synced.push(localPath);
  };

  const localFleet = rulebookPath("fleet", stateDir);
  pullAtomic(`${remoteStateDir}/rules/FLEET.md`, localFleet);

  if (opts.includeRouting) {
    const remoteRouting = opts.remoteRoutingPath ?? "~/.t3/workflows/mop/ROUTING.md";
    const localRouting =
      opts.localRoutingPath ?? join(homedir(), ".t3", "workflows", "mop", "ROUTING.md");
    pullAtomic(remoteRouting, localRouting);
  }
  return synced;
}

function flagValue(args: string[], name: string): string | undefined {
  const idx = args.indexOf(name);
  return idx >= 0 ? args[idx + 1] : undefined;
}

function main(argv: string[]): void {
  const [cmd, ...rest] = argv;
  if (!cmd || cmd === "-h" || cmd === "--help") {
    console.log("Usage: node rules.ts <list|add|retire|validate|sync> [options]");
    return;
  }
  if (cmd === "list") {
    const scope = (flagValue(rest, "--scope") || "all") as RuleScope | "all";
    const includeRetired = rest.includes("--all");
    const items = listRules(scope, { includeRetired });
    if (rest.includes("--json")) {
      console.log(JSON.stringify(items, null, 2));
      return;
    }
    for (const r of items) {
      console.log(`[${r.scope}] ${r.id} (${r.status}): ${r.title}`);
    }
    return;
  }
  if (cmd === "add") {
    const scope = (flagValue(rest, "--scope") || "fleet") as RuleScope;
    const id = flagValue(rest, "--id");
    const title = flagValue(rest, "--title");
    const body = flagValue(rest, "--body");
    if (!id || !title || !body) {
      throw new Error("add requires --id, --title, and --body");
    }
    const p = addRule({
      scope,
      id,
      title,
      body,
      applies: flagValue(rest, "--applies"),
      by: flagValue(rest, "--by"),
    });
    console.log(p);
    return;
  }
  if (cmd === "retire") {
    const scope = (flagValue(rest, "--scope") || "fleet") as RuleScope;
    const id = flagValue(rest, "--id");
    if (!id) throw new Error("retire requires --id");
    if (!retireRule(scope, id)) {
      process.stderr.write(`rule not found: ${id}\n`);
      process.exitCode = 1;
      return;
    }
    console.log(`retired ${id}`);
    return;
  }
  if (cmd === "validate") {
    const errors = validateRules();
    if (errors.length) {
      for (const e of errors) process.stderr.write(`${e}\n`);
      process.exitCode = 1;
      return;
    }
    console.log("ok");
    return;
  }
  if (cmd === "sync") {
    const host = flagValue(rest, "--from");
    if (!host) throw new Error("sync requires --from <ssh-host>");
    const synced = syncFromHost({
      host,
      remoteStateDir: flagValue(rest, "--remote-state-dir"),
      includeRouting: rest.includes("--routing"),
      remoteRoutingPath: flagValue(rest, "--remote-routing"),
      localRoutingPath: flagValue(rest, "--local-routing"),
    });
    for (const p of synced) console.log(`synced ${p}`);
    return;
  }
  throw new Error(`Unknown command: ${cmd}`);
}

function isDirectRun(): boolean {
  if (!process.argv[1]) return false;
  try {
    return realpathSync(fileURLToPath(import.meta.url)) === realpathSync(process.argv[1]);
  } catch {
    return fileURLToPath(import.meta.url) === process.argv[1];
  }
}

if (isDirectRun()) {
  try {
    main(process.argv.slice(2));
  } catch (err) {
    process.stderr.write(`${err instanceof Error ? err.message : String(err)}\n`);
    process.exit(1);
  }
}
