#!/usr/bin/env node
// Slim durable Markdown/text memory CLI for master-of-puppets ($MOP_STATE_DIR/notes/).
import {
  existsSync,
  mkdirSync,
  readdirSync,
  readFileSync,
  realpathSync,
  renameSync,
  unlinkSync,
  writeFileSync,
} from "node:fs";
import { homedir } from "node:os";
import { join } from "node:path";
import { fileURLToPath } from "node:url";

export function resolveStateDir(env: NodeJS.ProcessEnv = process.env): string {
  if (env.MOP_STATE_DIR) return env.MOP_STATE_DIR;
  const preferred = join(homedir(), ".local", "state", "master-of-puppets");
  const legacy = join(homedir(), ".local", "state", "machine-leases");
  if (existsSync(preferred)) return preferred;
  if (env.MACHINE_LEASE_DIR) return env.MACHINE_LEASE_DIR;
  if (existsSync(legacy)) return legacy;
  return preferred;
}

export function notesDir(stateDir: string = resolveStateDir()): string {
  return join(stateDir, "notes");
}

export function normalizeKey(key: string): string {
  const clean = key.trim().replace(/\.md$/i, "");
  if (!/^[a-zA-Z0-9][a-zA-Z0-9._-]{0,127}$/.test(clean) || clean.includes("..")) {
    throw new Error(`Invalid memory key: ${key}`);
  }
  return clean;
}

export function notePath(key: string, stateDir: string = resolveStateDir()): string {
  return join(notesDir(stateDir), `${normalizeKey(key)}.md`);
}

export function listNotes(stateDir: string = resolveStateDir()): string[] {
  const dir = notesDir(stateDir);
  if (!existsSync(dir)) return [];
  return readdirSync(dir)
    .filter((f) => f.endsWith(".md"))
    .map((f) => f.slice(0, -3))
    .sort();
}

export function getNote(key: string, stateDir: string = resolveStateDir()): string | null {
  const p = notePath(key, stateDir);
  return existsSync(p) ? readFileSync(p, "utf8") : null;
}

export function setNote(key: string, content: string, stateDir: string = resolveStateDir()): string {
  const dir = notesDir(stateDir);
  mkdirSync(dir, { recursive: true });
  const p = notePath(key, stateDir);
  const tmp = `${p}.${process.pid}.tmp`;
  writeFileSync(tmp, content.endsWith("\n") ? content : `${content}\n`, "utf8");
  renameSync(tmp, p);
  return p;
}

export const NOTE_WARN_BYTES = 8192;

export function appendNote(
  key: string,
  content: string,
  stateDir: string = resolveStateDir(),
  warnBytes: number = NOTE_WARN_BYTES,
): { path: string; bytes: number; warned: boolean } {
  const existing = getNote(key, stateDir) ?? "";
  const sep = existing && !existing.endsWith("\n") ? "\n" : "";
  const next = `${existing}${sep}${content}`;
  const p = setNote(key, next, stateDir);
  const bytes = Buffer.byteLength(next.endsWith("\n") ? next : `${next}\n`, "utf8");
  const warned = bytes > warnBytes;
  return { path: p, bytes, warned };
}

export function deleteNote(key: string, stateDir: string = resolveStateDir()): boolean {
  const p = notePath(key, stateDir);
  if (!existsSync(p)) return false;
  unlinkSync(p);
  return true;
}

function readInput(args: string[]): string {
  if (args.length > 0) return args.join(" ");
  return readFileSync(0, "utf8");
}

function main(argv: string[]): void {
  const [cmd, key, ...rest] = argv;
  if (!cmd || cmd === "-h" || cmd === "--help") {
    console.log("Usage: node memory.ts <list|get|set|append|delete> [key] [text...]");
    return;
  }
  if (cmd === "list") {
    for (const k of listNotes()) console.log(k);
    return;
  }
  if (!key) throw new Error(`${cmd} requires a <key>`);
  if (cmd === "get") {
    const text = getNote(key);
    if (text === null) {
      process.stderr.write(`not found: ${key}\n`);
      process.exitCode = 1;
      return;
    }
    process.stdout.write(text);
    return;
  }
  if (cmd === "set") {
    const input = readInput(rest);
    const p = setNote(key, input);
    const bytes = Buffer.byteLength(input.endsWith("\n") ? input : `${input}\n`, "utf8");
    if (bytes > NOTE_WARN_BYTES) {
      process.stderr.write(
        `[memory.ts] warning: note '${key}' is ${bytes} bytes (> ${NOTE_WARN_BYTES}); prune old entries and keep cursor notes compact\n`,
      );
    }
    console.log(p);
    return;
  }
  if (cmd === "append") {
    const res = appendNote(key, readInput(rest));
    if (res.warned) {
      process.stderr.write(
        `[memory.ts] warning: note '${key}' is ${res.bytes} bytes (> ${NOTE_WARN_BYTES}); compact with 'memory.ts set ${key} ...'\n`,
      );
    }
    console.log(res.path);
    return;
  }
  if (cmd === "delete") {
    console.log(deleteNote(key) ? "deleted" : "not_found");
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
