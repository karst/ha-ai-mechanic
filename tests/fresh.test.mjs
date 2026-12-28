import { expect, test } from "bun:test";
import { mkdirSync, mkdtempSync, utimesSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { answered, newestChat, startFresh } from "../linux/fresh.mjs";

const user = JSON.stringify({ type: "user", message: { content: [{ type: "tool_result" }] } });
const tool = JSON.stringify({ type: "assistant", message: { content: [{ type: "text" }, { type: "tool_use" }] } });
const final = JSON.stringify({ type: "assistant", message: { content: [{ type: "text", text: "Done" }] } });

test("sees whether an answer is finished", () => {
  expect(answered(`${user}\n${tool}\n${user}\n${final}\n`)).toBe(true);
  expect(answered(`${final}\n{"type":"system"}\n{"cut o`)).toBe(true);
  expect(answered(`${final}\n${user}\n`)).toBe(false);
  expect(answered(`${final}\n${tool}\n`)).toBe(false);
  expect(answered("")).toBe(false);
});

// A clock that only moves while waiting. `steps` changes the chat at a second.
async function run(steps) {
  const home = mkdtempSync(join(tmpdir(), "fresh-"));
  const folder = join(home, ".claude/projects/-home-me-ai-mechanic-agent");
  mkdirSync(folder, { recursive: true });
  mkdirSync(join(home, ".claude/projects/other"));
  writeFileSync(join(home, ".claude/projects/other/x.jsonl"), final);
  const file = join(folder, "a.jsonl");
  const start = 1_800_000_000_000;
  let time = start;
  let restarted;
  const put = (text) => {
    writeFileSync(file, text);
    utimesSync(file, time / 1000, time / 1000);
  };
  put(`${tool}\n`);
  await startFresh({
    home,
    now: () => time,
    wait: async (ms) => {
      time += ms;
      for (const [at, text] of steps) if (time - start >= at * 1000 && time - start < at * 1000 + ms) put(text);
    },
    restart: () => { restarted = (time - start) / 1000; },
  });
  expect(newestChat(home).file).toBe(file);
  return restarted;
}

test("waits until the reply is sent", async () => {
  const at = await run([[4, `${tool}\n${user}\n${tool}\n`], [30, `${user}\n${final}\n`]]);
  expect(at).toBeGreaterThan(38);
  expect(at).toBeLessThan(44);
});

test("doesn't wait forever", async () => {
  expect(await run([])).toBeLessThan(70);
  const busy = Array.from({ length: 200 }, (_, n) => [n * 4, `${user}\n`]);
  expect(await run(busy)).toBeLessThan(310);
});
