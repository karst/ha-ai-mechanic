// Adds one missing piece to Anthropic's Telegram plugin: messages that it has no
// code for are dropped without a word, such as text and pictures in one message
// (anthropics/claude-plugins-official#5724). Runs each time before Claude
// starts, because an update of the plugin removes it. Does nothing if the plugin
// can do this itself, or looks different from what is expected here.
import { spawnSync } from "node:child_process";
import { copyFileSync, existsSync, readFileSync, renameSync, writeFileSync } from "node:fs";
import { dirname, join, sep } from "node:path";
import { fileURLToPath } from "node:url";

const START = "// >>> AI Mechanic";
const END = "// <<< AI Mechanic";
const HELPER = "ai-mechanic-rich.mjs";

// Runs last, so only for messages that nothing else has handled. handleInbound
// and gate are the plugin's own: only people on the allowlist get through.
const HANDLER = `${START}: messages without a handler of their own
const { readRich, isUnread } = await import('./${HELPER}')
bot.on('message', async ctx => {
  const message = ctx.message as any
  if (message.rich_message) {
    const { text, pictures, files } = readRich(message.rich_message)
    const more = pictures.slice(1).map((p: any, i: number) => \`[picture \${i + 2} has file_id \${p.file_id}]\`)
    if (text || pictures.length || files.length) {
      const first = pictures[0]
      const load = first && (async () => {
        try {
          const file = await ctx.api.getFile(first.file_id)
          if (!file.file_path) return undefined
          const res = await fetch(\`https://api.telegram.org/file/bot\${TOKEN}/\${file.file_path}\`)
          if (!res.ok) return undefined
          const ext = (file.file_path.split('.').pop() ?? 'jpg').replace(/[^a-zA-Z0-9]/g, '')
          const id = String(first.file_unique_id).replace(/[^a-zA-Z0-9_-]/g, '')
          const path = join(INBOX_DIR, \`\${Date.now()}-\${id}.\${ext}\`)
          mkdirSync(INBOX_DIR, { recursive: true })
          writeFileSync(path, Buffer.from(await res.arrayBuffer()))
          return path
        } catch (err) {
          process.stderr.write('telegram channel: picture download failed\\n')
          return undefined
        }
      })
      const file = files[0]
      await handleInbound(ctx, [text || '(photo)', ...more].join('\\n'), load || undefined, file && {
        kind: file.kind, file_id: file.file_id, size: file.size, mime: safeName(file.mime), name: safeName(file.name),
      })
      return
    }
  }
  if (!isUnread(message)) return
  if (gate(ctx).action !== 'deliver') return
  await ctx.reply("I can't read this kind of message yet. Please send it as plain text, or as a photo with a caption.")
})
${END}

`;

// Everything the added piece builds on has to be there exactly once.
const NEEDED = [
  "async function handleInbound(\n  ctx: Context,\n  text: string,\n  downloadImage:",
  "function gate(ctx: Context): GateResult",
  "action: 'deliver'",
  "function safeName(",
  "const INBOX_DIR =",
  "\nbot.catch(",
];

function pluginFolder() {
  const root = join(process.env.HOME, ".claude", "plugins");
  const list = JSON.parse(readFileSync(join(root, "installed_plugins.json"), "utf8"));
  const found = list.plugins?.["telegram@claude-plugins-official"]?.[0]?.installPath;
  return found?.startsWith(root + sep) && existsSync(join(found, "server.ts")) ? found : null;
}

function fix() {
  if (process.env.AI_MECHANIC_FIX_TELEGRAM === "no") return "switched off";
  const folder = pluginFolder();
  if (!folder) return "the plugin wasn't found";
  const server = join(folder, "server.ts");
  let code = readFileSync(server, "utf8");
  const [from, to] = [code.indexOf(START), code.indexOf(END)];
  if (from >= 0 && to > from) code = code.slice(0, from) + code.slice(to + END.length + 2);
  else if (from < 0 && code.includes("rich_message")) return "the plugin can do this itself now";
  if (!NEEDED.every((part) => code.split(part).length === 2 || part.startsWith("action:") && code.includes(part))) {
    return "the plugin has changed, so it was left alone";
  }
  const fixed = code.replace("\nbot.catch(", () => `\n${HANDLER}bot.catch(`);
  if (from < 0) copyFileSync(server, `${server}.original`);
  copyFileSync(join(dirname(fileURLToPath(import.meta.url)), "telegram-rich.mjs"), join(folder, HELPER));
  const draft = join(folder, "ai-mechanic-draft.ts");
  writeFileSync(draft, fixed);
  const check = spawnSync("bun", ["build", "--no-bundle", draft], { encoding: "utf8" });
  if (check.status !== 0) return "the result had a mistake, so the plugin was left alone";
  renameSync(draft, server);
  return "ready";
}

try {
  console.log(`Telegram fix: ${fix()}`);
} catch (error) {
  console.log(`Telegram fix: skipped (${error.code ?? error.name})`);
}
