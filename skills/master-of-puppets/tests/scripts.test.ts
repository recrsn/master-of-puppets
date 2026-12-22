import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { mkdtempSync, rmSync, symlinkSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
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
  listRules,
  normalizeRepoKey,
  retireRule,
  rulebookPath,
  validateRules,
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
