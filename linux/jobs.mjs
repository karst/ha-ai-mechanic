// Updates Docker Compose projects, changes a safe setting in their files, or looks
// at the Bluetooth hardware, when the user asked for it in Telegram. Home Assistant only gives names and one
// checked value. Everything else comes from Docker itself, and only fixed commands are run, never through a shell.
import { spawn } from "node:child_process";
import { createHash } from "node:crypto";
import {
  existsSync, mkdirSync, readFileSync, readdirSync, unlinkSync, writeFileSync,
} from "node:fs";
import { dirname, isAbsolute, join } from "node:path";
import { setTimeout as sleep } from "node:timers/promises";
import { readBluetooth } from "./bluetooth.mjs";
import { checkImages } from "./images.mjs";
import { startFresh } from "./fresh.mjs";
import { Refused, changeSetting, readSettings } from "./compose-edit.mjs";

const { AI_MECHANIC_URL: url, AI_MECHANIC_KEY: key } = process.env;
const RETRY_MS = Number(process.env.AI_MECHANIC_RETRY_MS ?? 10_000);
const NAME = /^[a-z0-9][a-z0-9_-]{0,127}$/;
const BACKUPS = join(process.env.HOME, "ai-mechanic", "compose-backups");
const KEEP_BACKUPS = 20;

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
    signal: AbortSignal.timeout(40_000),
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

// Returns what Docker knows about a project, or why it can't be used.
async function locate(project) {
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
  return { ok: true, files, folder, compose };
}

async function update(project) {
  const place = await locate(project);
  if (!place.ok) return place;
  const { folder, compose } = place;
  const before = await containers(project);
  // First download everything: if that fails, nothing has been touched yet.
  const pull = await docker([...compose, "pull", "--quiet", "--ignore-buildable"], folder, 25);
  if (!pull.ok) return { ok: false, reason: pull.reason };
  const up = await docker([...compose, "up", "-d"], folder, 15);
  const after = await containers(project);
  const changed = [...after].filter(([name, id]) => before.get(name) !== id).map(([name]) => name);
  return up.ok ? { ok: true, changed } : { ok: false, reason: up.reason };
}

async function settings(project) {
  const place = await locate(project);
  if (!place.ok) return place;
  const services = {};
  for (const file of place.files) {
    Object.assign(services, readSettings(readFileSync(file, "utf8")));
  }
  return { ok: true, services };
}

const hash = (text) => createHash("sha256").update(text).digest("hex");

function write(file, text) {
  try {
    writeFileSync(file, text); // in place, so owner and permissions stay
  } catch {
    throw new Refused("no_write");
  }
}

function backUp(id, file, before, after) {
  mkdirSync(BACKUPS, { recursive: true, mode: 0o700 });
  const saved = JSON.stringify({ file, before, after: hash(after) });
  writeFileSync(join(BACKUPS, `${Date.now()}-${id}.json`), saved, { mode: 0o600 });
  for (const old of readdirSync(BACKUPS).sort().slice(0, -KEEP_BACKUPS)) {
    unlinkSync(join(BACKUPS, old));
  }
}

// Uses a new version of a file. If Docker doesn't accept it, the old one returns.
async function apply(place, service, file, before, after) {
  write(file, after);
  const one = [...place.compose, "up", "-d", "--no-deps", service];
  let step = await docker([...place.compose, "config", "--quiet"], place.folder);
  if (step.ok) {
    const pull = ["pull", "--quiet", "--ignore-buildable", service];
    step = await docker([...place.compose, ...pull], place.folder, 25);
  }
  if (!step.ok) {
    write(file, before); // the container itself hasn't been touched yet
    return { ok: false, reason: step.reason, put_back: true };
  }
  step = await docker(one, place.folder, 10);
  if (step.ok) return { ok: true };
  write(file, before);
  await docker(one, place.folder, 10);
  return { ok: false, reason: step.reason, put_back: true };
}

async function change({ id, project, service, setting, old, value }) {
  const place = await locate(project);
  if (!place.ok) return place;
  const texts = place.files.map((file) => [file, readFileSync(file, "utf8")]);
  const own = texts.filter(([, text]) => Object.hasOwn(readSettings(text), service));
  if (own.length !== 1) return { ok: false, reason: own.length ? "too_complex" : "no_service" };
  const [[file, before]] = own;
  const after = changeSetting(before, service, setting, old, value);
  backUp(id, file, before, after);
  return apply(place, service, file, before, after);
}

async function undo({ project, service, change: id }) {
  const place = await locate(project);
  if (!place.ok) return place;
  const name = /^[0-9a-f]{32}$/.test(id) && existsSync(BACKUPS)
    ? readdirSync(BACKUPS).find((file) => file.endsWith(`-${id}.json`))
    : undefined;
  if (!name) return { ok: false, reason: "changed_since" };
  const saved = JSON.parse(readFileSync(join(BACKUPS, name), "utf8"));
  if (!place.files.includes(saved.file)) return { ok: false, reason: "changed_since" };
  const now = readFileSync(saved.file, "utf8");
  if (hash(now) !== saved.after) return { ok: false, reason: "changed_since" };
  return apply(place, service, saved.file, now, saved.before);
}

// Lets the normal updater run now. It only installs the tested version from GitHub.
async function updateSelf() {
  writeFileSync(join(process.env.HOME, "ai-mechanic", "update-now"), "");
  const args = ["--user", "start", "--no-block", "ai-mechanic-update.service"];
  const ok = await new Promise((resolve) => {
    const child = spawn("systemctl", args, { stdio: "ignore" });
    child.on("error", () => resolve(false));
    child.on("close", (code) => resolve(code === 0));
  });
  return ok ? { ok } : { ok, reason: "other" };
}

const KINDS = { update: (job) => update(job.project), settings: (job) => settings(job.project), change, undo,
  update_self: updateSelf,
  fresh: () => ({ ok: true }), // the work follows after the answer, see below
  image_updates: () => checkImages({ docker }),
  bluetooth: async () => ({ ok: true, ...(await readBluetooth()) }) };

async function work(job) {
  try {
    if (!Object.hasOwn(KINDS, job.kind)) return { ok: false, reason: "not_allowed" };
    if (job.service !== undefined && !/^[a-zA-Z0-9][\w.-]{0,127}$/.test(job.service)) {
      return { ok: false, reason: "no_service" };
    }
    return await KINDS[job.kind](job);
  } catch (error) {
    return { ok: false, reason: error instanceof Refused ? error.message : "other" };
  }
}

let job;
try {
  ({ job } = await post({ abilities: Object.keys(KINDS), wait: true }));
} catch {
  process.exit(0); // Home Assistant is away for a moment
}
if (job) {
  const result = { id: job.id, ...(await work(job)) };
  let sent = false;
  // Home Assistant itself may be restarting because of this update.
  for (let attempt = 0; attempt < 90; attempt += 1) {
    try {
      await post({ result });
      sent = true;
      break;
    } catch {
      await sleep(RETRY_MS);
    }
  }
  if (sent && job.kind === "fresh") await startFresh();
}
