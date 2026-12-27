import { expect, test } from "bun:test";
import { isUnread, readRich } from "../linux/telegram-rich.mjs";

const photo = (id) => ({ type: "photo", photo: [{ file_id: `${id}-small` }, { file_id: id }] });
const p = (text) => ({ type: "paragraph", text });

test("text with a picture below it", () => {
  const { text, pictures } = readRich({ blocks: [p("The card is broken"), photo("a")] });
  expect(text).toBe("The card is broken\n\n[picture 1]");
  expect(pictures.map((x) => x.file_id)).toEqual(["a"]);
});

test("everything else that Telegram allows", () => {
  const { text, pictures, files } = readRich({ blocks: [
    { type: "heading", size: 2, text: ["My ", { type: "bold", text: "card" }] },
    p([{ type: "url", text: "here", url: "https://x.y" }, " ", { type: "code", text: "sensor.a" }, { type: "custom_emoji", alternative_text: "🙂" }]),
    { type: "list", items: [{ label: "1.", blocks: [p("one"), photo("b")] }, { label: "", has_checkbox: true, is_checked: true, blocks: [p("two")] }] },
    { type: "table", cells: [[{ text: "a" }, { text: "b" }], [{ text: "1" }, {}]] },
    { type: "pre", language: "yaml", text: "x: 1" }, { type: "divider" },
    { type: "blockquote", blocks: [p("quote")], credit: "me" },
    { type: "details", summary: "More", blocks: [p("hidden")] },
    { type: "collage", blocks: [photo("c"), photo("d")], caption: { text: "both" } },
    { type: "document", document: { file_id: "f", file_name: "x.yaml" }, caption: { text: "file" } },
    { type: "something_new", text: "still readable" }, { type: "something_new_too" },
  ] });
  for (const part of ["## My card", "here (https://x.y) `sensor.a`🙂", "1. one\n  [picture 1]", "- [x] two", "| a | b |\n| 1 |  |", "```yaml\nx: 1\n```", "> quote\n> me", "More\nhidden", "[picture 2]\n\n[picture 3]\nboth", "[document: file]", "still readable"]) {
    expect(text).toContain(part);
  }
  expect([pictures.length, files[0].file_id]).toEqual([3, "f"]);
});

test("odd input doesn't break it", () => {
  for (const blocks of [undefined, [], [{}], [{ type: "photo" }], [{ type: "photo", photo: [] }], [{ type: "list" }], [{ type: "table" }]]) {
    expect(readRich({ blocks }).pictures).toEqual([]);
  }
  expect(readRich({ blocks: [p("x".repeat(99_999))] }).text.length).toBeLessThan(31_000);
  expect(isUnread({ pinned_message: {} })).toBe(false);
  expect(isUnread({ location: {} })).toBe(true);
});
