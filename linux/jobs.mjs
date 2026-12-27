// Updates Docker Compose projects when the user asked for it in Telegram.
// Home Assistant only gives a project name. Everything else comes from Docker
// itself, and only fixed commands are run, never through a shell.
import { spawn } from "node:child_process";
import { existsSync } from "node:fs";
import { dirname, isAbsolute } from "node:path";
import { setTimeout as sleep } from "node:timers/promises";

const { AI_MECHANIC_URL: url, AI_MECHANIC_KEY: key } = process.env;
const RETRY_MS = Number(process.env.AI_MECHANIC_RETRY_MS ?? 10_000);
const NAME = /^[a-z0-9][a-z0-9_-]{0,127}$/;

// Docker's messages can hold secrets, so only the kind of problem is sent on.
const REASONS = [
  ["no_permission", /permission denied.*docker|docker\.sock/i],
  ["no_space", /no space left/i],
  ["rate_limit", /toomanyrequests|rate limit/i],
  ["not_found", /pull access denied|manifest (unknown|for)|not found|unauthorized/i],
  ["port_in_use", /port is already allocated|address already in use/i],
  ["bad_file", /yaml|validating|invalid (compose|interpolation)|required variable/i],
  ["network", /timeout|timed out|no such host|connection (refused|reset)|TLS|EOF/i],
];

async function post(body) {
  const answer = await fetch(`${url}/api/ai_mechanic/heartbeat`, {
    method: "POST",
    headers: { Authorization: `Bearer ${key}`, "Content-Type": "application/json" },
    body: JSON.stringify({ worker: true, ...body }),
    signal: AbortSignal.timeout(20_000),
  });
  if (!answer.ok) throw new Error(`status ${answer.status}`);
  return answer.json();
}

function docker(args, cwd, minutes = 1) {
  // Compose fills in variables from its environment: keep our key out of it.
  const env = Object.fromEntries(
    Object.entries(process.env).filter(([name]) => !name.startsWith("AI_MECHANIC_")),
  );
  return new Promise((resolve) => {
    let out = "";
    let err = "";
    let late = false;
    const child = spawn("docker", args, { cwd, env, stdio: ["ignore", "pipe", "pipe"] });
    const timer = setTimeout(() => {
      late = true;
      child.kill();
    }, minutes * 60_000);
    child.stdout.on("data", (data) => (out += data));
    child.stderr.on("data", (data) => (err = (err + data).slice(-20_000)));
    const done = (code) => {
      clearTimeout(timer);
      const known = REASONS.find(([, pattern]) => pattern.test(err));
      resolve({ ok: code === 0, out, reason: late ? "too_slow" : (known?.[0] ?? "other") });
    };
    child.on("error", () => done(-1));
    child.on("close", done);
  });
}

async function containers(project) {
  const { out } = await docker([
    "ps", "-a", "--no-trunc",
    "--filter", `label=com.docker.compose.project=${project}`,
    "--format", "{{.Names}} {{.ID}}",
  ]);
  return new Map(out.trim().split("\n").filter(Boolean).map((line) => line.split(" ")));
}

async function update(project) {
  if (typeof project !== "string" || !NAME.test(project)) {
    return { ok: false, reason: "unknown_project" };
  }
  const list = await docker(["compose", "ls", "-a", "--format", "json"]);
  if (!list.ok) return { ok: false, reason: list.reason };
  let found;
  try {
    found = JSON.parse(list.out).find((p) => p.Name === project);
  } catch {
    return { ok: false, reason: "other" };
  }
  if (!found) return { ok: false, reason: "unknown_project" };
  const files = String(found.ConfigFiles).split(",");
  if (!files.every((file) => isAbsolute(file) && existsSync(file))) {
    return { ok: false, reason: "files_missing" };
  }
  const folder = dirname(files[0]);
  const compose = ["compose", "-p", project, ...files.flatMap((file) => ["-f", file])];

  const before = await containers(project);
  // First download everything: if that fails, nothing has been touched yet.
  const pull = await docker([...compose, "pull", "--quiet", "--ignore-buildable"], folder, 25);
  if (!pull.ok) return { ok: false, reason: pull.reason };
  const up = await docker([...compose, "up", "-d"], folder, 15);
  const after = await containers(project);
  const changed = [...after].filter(([name, id]) => before.get(name) !== id).map(([name]) => name);
  return up.ok ? { ok: true, changed } : { ok: false, reason: up.reason };
}

let job;
try {
  ({ job } = await post({}));
} catch {
  process.exit(0); // Home Assistant is away for a moment
}
if (job) {
  const result = { id: job.id, ...(await update(job.project)) };
  // Home Assistant itself may be restarting because of this update.
  for (let attempt = 0; attempt < 90; attempt += 1) {
    try {
      await post({ result });
      break;
    } catch {
      await sleep(RETRY_MS);
    }
  }
}
