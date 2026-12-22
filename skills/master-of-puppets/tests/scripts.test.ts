import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import {
  copyFileSync,
  existsSync,
  mkdirSync,
  mkdtempSync,
  readdirSync,
  readFileSync,
  rmSync,
  symlinkSync,
  unlinkSync,
  writeFileSync,
} from "node:fs";
import { tmpdir } from "node:os";
import { dirname, join } from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";
import {
  appendNote,
  deleteNote,
  getNote,
  listNotes,
  setNote,
} from "../scripts/memory.ts";
import {
  addRule,
  executeRuleWrite,
  listRules,
  normalizeRepoKey,
  pushToHost,
  retireRule,
  rulebookPath,
  syncConfigPath,
  syncFromHost,
  validateRules,
  type ExecFileFn,
} from "../scripts/rules.ts";

test("memory.ts reads, writes, appends, lists, and deletes notes with key validation", () => {
  const dir = mkdtempSync(join(tmpdir(), "mop-mem-"));
  try {
    assert.deepEqual(listNotes(dir), []);
    assert.equal(getNote("checkpoint", dir), null);

    setNote("checkpoint", "line 1", dir);
    const app = appendNote("checkpoint", "line 2", dir);
    assert.equal(app.warned, false);
    assert.equal(getNote("checkpoint", dir), "line 1\nline 2\n");
    assert.deepEqual(listNotes(dir), ["checkpoint"]);

    const big = appendNote("checkpoint", "x".repeat(9000), dir);
    assert.equal(big.warned, true);
    assert.ok(big.bytes > 8192);

    const scriptPath = fileURLToPath(new URL("../scripts/memory.ts", import.meta.url));
    const setRes = spawnSync(process.execPath, [scriptPath, "set", "oversized"], {
      env: { ...process.env, MOP_STATE_DIR: dir },
      input: "y".repeat(9000),
      encoding: "utf8",
    });
    assert.equal(setRes.status, 0);
    assert.match(setRes.stderr, /warning: note 'oversized' is \d+ bytes \(> 8192\)/);
    assert.equal(deleteNote("oversized", dir), true);

    assert.throws(() => setNote("../escape", "bad", dir), /Invalid memory key/);
    assert.equal(deleteNote("checkpoint", dir), true);
    assert.equal(deleteNote("checkpoint", dir), false);
    assert.deepEqual(listNotes(dir), []);
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});

test("rules.ts adds, lists, retires, and validates fleet and machine Markdown rulebooks", () => {
  const dir = mkdtempSync(join(tmpdir(), "mop-rules-"));
  try {
    addRule(
      {
        scope: "fleet",
        id: "r-trace-root-cause",
        title: "Always trace failure root cause",
        body: "Trace upstream logs before closing or escalating an alert.",
        by: "user",
      },
      dir,
    );
    addRule(
      {
        scope: "machine",
        id: "r-local-ci",
        title: "Run unit tests locally",
        body: "Run focused tests before pushing.",
      },
      dir,
    );

    assert.equal(rulebookPath("fleet", dir), join(dir, "rules", "FLEET.md"));
    assert.deepEqual(validateRules(dir), []);
    assert.equal(listRules("all", { stateDir: dir }).length, 2);
    assert.throws(
      () =>
        addRule(
          { scope: "fleet", id: "r-trace-root-cause", title: "Dup", body: "Dup" },
          dir,
        ),
      /Rule already exists/,
    );

    assert.equal(retireRule("fleet", "r-trace-root-cause", dir), true);
    assert.equal(listRules("fleet", { stateDir: dir }).length, 0);
    assert.equal(listRules("fleet", { stateDir: dir, includeRetired: true }).length, 1);
    assert.equal(rulebookPath("fleet", dir), join(dir, "rules", "FLEET.md"));
    assert.deepEqual(validateRules(dir), []);

    // Repo-scoped rules (rules/repos/<owner--repo>.md)
    assert.equal(normalizeRepoKey("owner/example-app.git"), "owner--example-app");
    assert.throws(() => normalizeRepoKey("../escape"), /Invalid repo key/);
    addRule(
      {
        scope: "repo",
        repo: "owner/example-app",
        id: "r-app-migrations",
        title: "Require approval for DB migrations",
        body: "Record a decision before merging schema migrations.",
      },
      dir,
    );
    addRule(
      {
        scope: "repo",
        repo: "owner/other-repo",
        id: "r-other-docs",
        title: "Skip heavy E2E for docs-only PRs",
        body: "Run lint only for markdown changes.",
      },
      dir,
    );
    assert.equal(
      rulebookPath("repo", dir, "owner/example-app"),
      join(dir, "rules", "repos", "owner--example-app.md"),
    );
    assert.equal(listRules("repo", { stateDir: dir, repo: "owner/example-app" }).length, 1);
    assert.equal(listRules("all", { stateDir: dir, repo: "owner/example-app" }).length, 2); // machine + example-app
    assert.equal(listRules("all", { stateDir: dir }).length, 3); // machine + both repos
    assert.deepEqual(validateRules(dir), []);
    assert.equal(retireRule("repo", "r-app-migrations", dir, "owner/example-app"), true);
    assert.equal(listRules("repo", { stateDir: dir, repo: "owner/example-app" }).length, 0);
    assert.deepEqual(validateRules(dir), []);
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});

test("rules.ts and memory.ts execute main() when invoked via symlinked paths", () => {
  const dir = mkdtempSync(join(tmpdir(), "mop-sym-"));
  try {
    const scriptsDir = fileURLToPath(new URL("../scripts", import.meta.url));
    const linkDir = join(dir, "linked-scripts");
    symlinkSync(scriptsDir, linkDir);

    const rulesRes = spawnSync(process.execPath, [join(linkDir, "rules.ts"), "validate"], {
      env: { ...process.env, MOP_STATE_DIR: dir },
      encoding: "utf8",
    });
    assert.equal(rulesRes.status, 0);
    assert.equal(rulesRes.stdout.trim(), "ok");

    const memSet = spawnSync(process.execPath, [join(linkDir, "memory.ts"), "set", "sym-note", "hello"], {
      env: { ...process.env, MOP_STATE_DIR: dir },
      encoding: "utf8",
    });
    assert.equal(memSet.status, 0);
    assert.match(memSet.stdout.trim(), /sym-note\.md$/);

    const memGet = spawnSync(process.execPath, [join(linkDir, "memory.ts"), "get", "sym-note"], {
      env: { ...process.env, MOP_STATE_DIR: dir },
      encoding: "utf8",
    });
    assert.equal(memGet.status, 0);
    assert.equal(memGet.stdout.trim(), "hello");
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});

test("rules.ts SCP sync copies fleet + repo rules, never machine.md, and enforces single-writer on replicas", () => {
  const root = mkdtempSync(join(tmpdir(), "mop-sync-"));
  const primaryDir = join(root, "primary");
  const replicaDir = join(root, "replica");
  try {
    // Seed primary with fleet, machine, and two repo rulebooks
    addRule(
      { scope: "fleet", id: "r-fleet-1", title: "Fleet rule", body: "Applies fleet-wide." },
      primaryDir,
    );
    addRule(
      { scope: "machine", id: "r-primary-machine", title: "Primary machine", body: "Primary only." },
      primaryDir,
    );
    addRule(
      {
        scope: "repo",
        repo: "owner/app",
        id: "r-app-1",
        title: "App rule",
        body: "Applies to owner/app.",
      },
      primaryDir,
    );

    // Seed replica with its own machine.md and a stale repo file
    addRule(
      { scope: "machine", id: "r-replica-machine", title: "Replica machine", body: "Replica only." },
      replicaDir,
    );
    mkdirSync(join(replicaDir, "rules", "repos"), { recursive: true });
    writeFileSync(join(replicaDir, "rules", "repos", "owner--stale.md"), "# Repo Rules\n", "utf8");

    const calls: Array<{ file: string; args: readonly string[] }> = [];
    const resolveFakeRemote = (spec: string): string => {
      const idx = spec.indexOf(":");
      const rel = spec.slice(idx + 1).replace(/^~\/\.local\/state\/master-of-puppets/, primaryDir);
      return rel;
    };

    const fakeExec: ExecFileFn = (file, args, options) => {
      calls.push({ file, args });
      if (file === "scp") {
        const [, src, dst] = args;
        if (src.includes(":")) {
          const actualSrc = resolveFakeRemote(src);
          mkdirSync(dirname(dst), { recursive: true });
          copyFileSync(actualSrc, dst);
        } else {
          const actualDst = resolveFakeRemote(dst);
          mkdirSync(dirname(actualDst), { recursive: true });
          copyFileSync(src, actualDst);
        }
        return "";
      }
      if (file === "ssh") {
        const cmd = args[args.length - 1];
        if (cmd.includes("_apply-stdin")) {
          const payload = JSON.parse(options?.input ?? "{}");
          const out = executeRuleWrite(payload, { stateDir: primaryDir, fromStdinForward: true });
          return payload.op === "retire"
            ? out.result
              ? `retired ${payload.id}\n`
              : "not_found\n"
            : `${out.result}\n`;
        }
        if (cmd.includes("ls -1")) {
          const reposDir = join(primaryDir, "rules", "repos");
          return existsSync(reposDir) ? `${readdirSync(reposDir).join("\n")}\n` : "";
        }
        if (cmd.startsWith("mkdir -p")) return "";
        if (cmd.startsWith("mv ")) {
          const m = cmd.match(/^mv "([^"]+)" "([^"]+)"$/);
          if (m) {
            const from = m[1].replace(/^\$HOME\/\.local\/state\/master-of-puppets/, primaryDir);
            const to = m[2].replace(/^\$HOME\/\.local\/state\/master-of-puppets/, primaryDir);
            copyFileSync(from, to);
            unlinkSync(from);
          }
          return "";
        }
        if (cmd.startsWith("rm -f")) return "";
      }
      return "";
    };

    // 1. syncFromHost pulls FLEET.md + rules/repos/owner--app.md, prunes stale repo, preserves replica machine.md
    const synced = syncFromHost({
      host: "primary-host",
      stateDir: replicaDir,
      execFile: fakeExec,
    });
    assert.equal(synced.length, 2);
    assert.equal(
      readFileSync(join(replicaDir, "rules", "FLEET.md"), "utf8"),
      readFileSync(join(primaryDir, "rules", "FLEET.md"), "utf8"),
    );
    assert.equal(
      readFileSync(join(replicaDir, "rules", "repos", "owner--app.md"), "utf8"),
      readFileSync(join(primaryDir, "rules", "repos", "owner--app.md"), "utf8"),
    );
    assert.equal(existsSync(join(replicaDir, "rules", "repos", "owner--stale.md")), false);
    assert.match(
      readFileSync(join(replicaDir, "rules", "machine.md"), "utf8"),
      /r-replica-machine/,
    );
    assert.doesNotMatch(
      readFileSync(join(replicaDir, "rules", "machine.md"), "utf8"),
      /r-primary-machine/,
    );

    // 2. Replica in refuse mode blocks local fleet/repo edits without modifying files, but allows machine edits
    writeFileSync(
      syncConfigPath(replicaDir),
      JSON.stringify({ role: "replica", primary: "primary-host", replicaWriteMode: "refuse" }),
      "utf8",
    );
    assert.throws(
      () =>
        executeRuleWrite(
          { op: "add", scope: "fleet", id: "r-blocked", title: "Blocked", body: "Nope" },
          { stateDir: replicaDir, execFile: fakeExec },
        ),
      /Refusing local fleet rule add on replica host/,
    );
    assert.throws(
      () =>
        executeRuleWrite(
          {
            op: "retire",
            scope: "repo",
            repo: "owner/app",
            id: "r-app-1",
          },
          { stateDir: replicaDir, execFile: fakeExec },
        ),
      /Refusing local repo rule retire on replica host/,
    );
    // Machine scope still edits locally
    executeRuleWrite(
      { op: "add", scope: "machine", id: "r-replica-local-2", title: "Local", body: "Local ok." },
      { stateDir: replicaDir, execFile: fakeExec },
    );
    assert.equal(listRules("machine", { stateDir: replicaDir }).length, 2);

    // 3. Replica in forward mode forwards fleet/repo add+retire to primary and pulls back
    writeFileSync(
      syncConfigPath(replicaDir),
      JSON.stringify({ role: "replica", primary: "primary-host", replicaWriteMode: "forward" }),
      "utf8",
    );
    const fwdAdd = executeRuleWrite(
      {
        op: "add",
        scope: "repo",
        repo: "owner/app",
        id: "r-app-2",
        title: "Forwarded rule",
        body: "Edited on primary then pulled.",
      },
      { stateDir: replicaDir, execFile: fakeExec },
    );
    assert.equal(fwdAdd.forwardedTo, "primary-host");
    assert.equal(
      readFileSync(join(replicaDir, "rules", "repos", "owner--app.md"), "utf8"),
      readFileSync(join(primaryDir, "rules", "repos", "owner--app.md"), "utf8"),
    );
    assert.equal(listRules("repo", { stateDir: replicaDir, repo: "owner/app" }).length, 2);

    // 4. pushToHost pushes FLEET.md + rules/repos/*.md and never pushes machine.md
    const pushCalls: string[] = [];
    const pushExec: ExecFileFn = (file, args) => {
      pushCalls.push(`${file} ${args.join(" ")}`);
      return "";
    };
    const pushed = pushToHost({ host: "peer-host", stateDir: primaryDir, execFile: pushExec });
    assert.equal(pushed.length, 2);
    assert.ok(pushed.some((p) => p.endsWith("/rules/FLEET.md")));
    assert.ok(pushed.some((p) => p.endsWith("/rules/repos/owner--app.md")));
    assert.ok(!pushed.some((p) => p.includes("machine.md")));
    assert.ok(!pushCalls.some((c) => c.includes("machine.md")));
  } finally {
    rmSync(root, { recursive: true, force: true });
  }
});
