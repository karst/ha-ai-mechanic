// Starts a fresh chat when the user asked for it: first waits until Claude has
// sent its answer, then restarts only Claude's own service.
import { spawnSync } from "node:child_process";
import { closeSync, fstatSync, openSync, readSync, readdirSync, statSync } from "node:fs";
import { join } from "node:path";
import { setTimeout as sleep } from "node:timers/promises";

const TAIL = 200_000;

// The conversation that was used last.
export function newestChat(home) {
  const base = join(home, ".claude", "projects");
  let newest;
  let folders = [];
  try {
    folders = readdirSync(base).filter((name) => name.includes("ai-mechanic-agent"));
  } catch { /* no chat yet */ }
  for (const folder of folders) {
    for (const name of readdirSync(join(base, folder)).filter((file) => file.endsWith(".jsonl"))) {
      const file = join(base, folder, name);
      const changed = statSync(file).mtimeMs;
      if (!newest || changed > newest.changed) newest = { file, changed };
    }
  }
  return newest;
}

function tail(file) {
  const handle = openSync(file, "r");
  try {
    const size = fstatSync(handle).size;
    const buffer = Buffer.alloc(Math.min(size, TAIL));
    readSync(handle, buffer, 0, buffer.length, size - buffer.length);
    return buffer.toString("utf8");
  } finally {
    closeSync(handle);
  }
}

// Whether the last thing in the chat is a finished answer. Only the kind of
// message is looked at, never what it says.
export function answered(text) {
  for (const line of text.split("\n").reverse()) {
    let entry;
    try {
      entry = JSON.parse(line);
    } catch {
      continue; // empty, or cut off
    }
    if (entry?.type === "user") return false;
    if (entry?.type !== "assistant") continue;
    const content = entry.message?.content;
    return !(Array.isArray(content) && content.some((part) => part?.type === "tool_use"));
  }
  return false;
}

// Whether the last answer in the newest chat is finished, so nothing waits for Allow.
export function finished(home) {
  const chat = newestChat(home);
  return !chat || answered(tail(chat.file));
}

export async function startFresh({
  home = process.env.HOME,
  wait = sleep,
  now = Date.now,
  restart = () => spawnSync("systemctl", ["--user", "try-restart", "ai-mechanic.service"], { stdio: "ignore" }),
} = {}) {
  const start = now();
  while (now() - start < 300_000) {
    await wait(2_000);
    let chat;
    let done = false;
    try {
      chat = newestChat(home);
      done = Boolean(chat) && answered(tail(chat.file));
    } catch { /* it changed just now */ }
    const quiet = now() - Math.max(chat?.changed ?? 0, start);
    if (quiet > (done ? 8_000 : 60_000)) break;
  }
  restart();
}

if (import.meta.main) process.exit(finished(process.env.HOME) ? 0 : 1);
