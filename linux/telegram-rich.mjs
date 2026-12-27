// Turns Telegram's rich messages (text with pictures, lists or tables in one
// message) into plain text and a list of pictures. Used by the Telegram plugin,
// see fix-telegram.mjs.

const MAX_TEXT = 30_000;

export function readRich(message) {
  const pictures = [];
  const files = [];

  const inline = (text) => {
    if (text === undefined || text === null) return "";
    if (typeof text === "string") return text;
    if (Array.isArray(text)) return text.map(inline).join("");
    const inner = inline(text.text);
    if (text.type === "url" && text.url && text.url !== inner) return `${inner} (${text.url})`;
    if (text.type === "code") return `\`${inner}\``;
    return inner || text.alternative_text || text.expression || inline(text.button?.text);
  };

  const indent = (text, first, rest) =>
    text.split("\n").map((line, at) => (at ? rest : first) + line).join("\n");

  const media = (block) => {
    const { type } = block;
    const caption = inline(block.caption?.text ?? block.caption);
    const behind = caption ? `: ${caption}` : "";
    if (type === "photo" && Array.isArray(block.photo) && block.photo.length > 0) {
      pictures.push(block.photo.at(-1)); // the largest one is last
      return `[picture ${pictures.length}${behind}]`;
    }
    const file = block[type];
    if (file?.file_id) {
      files.push({ kind: type, file_id: file.file_id, size: file.file_size, mime: file.mime_type, name: file.file_name });
      return `[${type}${behind}]`;
    }
    return "";
  };

  const one = (block) => {
    switch (block.type) {
      case "heading":
        return `${"#".repeat(block.size ?? 1)} ${inline(block.text)}`;
      case "pre":
        return `\`\`\`${block.language ?? ""}\n${inline(block.text)}\n\`\`\``;
      case "divider":
        return "---";
      case "mathematical_expression":
        return block.expression ?? "";
      case "list":
        return (block.items ?? [])
          .map((item) => {
            const box = item.has_checkbox ? (item.is_checked ? "[x] " : "[ ] ") : "";
            return indent(all(item.blocks, "\n"), `${item.label || "-"} ${box}`, "  ");
          })
          .join("\n");
      case "table":
        return [
          inline(block.caption),
          ...(block.cells ?? []).map((row) => `| ${row.map((cell) => inline(cell.text)).join(" | ")} |`),
        ].filter(Boolean).join("\n");
      case "blockquote":
      case "expandable_blockquote":
        return indent([all(block.blocks), inline(block.credit)].filter(Boolean).join("\n"), "> ", "> ");
      case "details":
        return [inline(block.summary), all(block.blocks)].filter(Boolean).join("\n");
      case "map":
        return block.location ? `[place: ${block.location.latitude}, ${block.location.longitude}]` : "";
      default:
        if (Array.isArray(block.blocks)) {
          return [all(block.blocks), inline(block.caption?.text)].filter(Boolean).join("\n");
        }
        return media(block) || inline(block.text);
    }
  };

  const all = (blocks, between = "\n\n") => (blocks ?? []).map(one).filter(Boolean).join(between);

  let text = all(message.blocks);
  if (text.length > MAX_TEXT) text = `${text.slice(0, MAX_TEXT)}…`;
  return { text, pictures, files };
}

const READABLE_INSTEAD = [
  "animation", "checklist", "contact", "dice", "game", "live_photo", "location",
  "paid_media", "poll", "rich_message", "story", "venue",
];

// Something a person sent, and not a notice such as "message pinned".
export const isUnread = (message) => READABLE_INSTEAD.some((kind) => message[kind] !== undefined);
