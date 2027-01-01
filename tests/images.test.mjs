import { expect, test } from "bun:test";
import { checkImages, parseImage } from "../linux/images.mjs";

const sha = (c) => `sha256:${c.repeat(64)}`;
const id = (n) => n.toString(16).padStart(64, "0");

test("names of images", () => {
  expect(parseImage("nginx")).toMatchObject({ host: "registry-1.docker.io", path: "library/nginx", tag: "latest" });
  expect(parseImage("docker.io/a/b:1.2")).toMatchObject({ host: "registry-1.docker.io", path: "a/b", tag: "1.2" });
  expect(parseImage("lscr.io/linuxserver/sonarr")).toMatchObject({ host: "lscr.io", path: "linuxserver/sonarr", tag: "latest" });
  expect(parseImage("localhost:5000/x:y")).toMatchObject({ host: "localhost:5000", path: "x", tag: "y" });
  expect(parseImage(`a/b:1@${sha("a")}`).digest).toBe(sha("a"));
  for (const wrong of [sha("a"), "a".repeat(64), "a b", "../x", "x:$(id)", ""]) expect(parseImage(wrong)).toBeUndefined();
});

function house(list, registry, { buildx = {} } = {}) {
  const used = [];
  const asked = [];
  const docker = async (args) => {
    used.push(args);
    if (args[0] === "ps") return { ok: true, out: list.map((_, n) => id(n + 1)).join("\n") };
    if (args[0] === "inspect") {
      return { ok: false, out: list.map(([name, image, , project = "p"], n) =>
        `${id(n + 1)}|/${name}|${sha((n + 1).toString(16))}|${image}|${project}`).join("\n") + "\n" };
    }
    if (args[0] === "image") {
      return { ok: true, out: list.map(([, image, digest], n) => digest === undefined ? "" :
        `${sha((n + 1).toString(16))}|${JSON.stringify(digest ? [`${image.split(":")[0]}@${digest}`] : [])}`).join("\n") };
    }
    const digest = buildx[args[3]];
    return { ok: Boolean(digest), out: JSON.stringify({ digest }) };
  };
  const request = async (url, options = {}) => {
    asked.push([options.method ?? "GET", url]);
    const { host, pathname } = new URL(url);
    if (pathname === "/token") return Response.json({ token: `for ${new URL(url).searchParams.get("scope")}` });
    const answer = registry[`${host}${pathname}`];
    if (answer === undefined) throw new Error("no network");
    if (typeof answer === "number") return new Response(null, { status: answer });
    if (!options.headers.Authorization) {
      return new Response(null, { status: 401, headers: {
        "www-authenticate": `Bearer realm="https://auth.test/token",service="s",scope="repository:x:pull"` } });
    }
    expect(options.headers.Authorization).toBe("Bearer for repository:x:pull");
    return new Response(null, { headers: { "docker-content-digest": answer } });
  };
  return { docker, request, used, asked };
}

test("compares what runs with the registry, and downloads nothing", async () => {
  const hub = "registry-1.docker.io/v2";
  const { docker, request, used, asked } = house([
    ["old", "nginx", sha("a")], ["fine", "a/b:1.2.3", sha("b")], ["twin", "nginx", sha("c")],
    ["mine", "ghcr.io/me/app", sha("a"), "me"], ["gone", "ghcr.io/me/gone", sha("a")],
    ["local", "built", ""], ["pinned", `a/b@${sha("a")}`, sha("a")], ["limit", "a/limit", sha("a")],
    ["down", "other.test/x", sha("a"), "<no value>"], ["lost", "a/lost", undefined], ["nameless", sha("e"), sha("a")],
  ], {
    [`${hub}/library/nginx/manifests/latest`]: sha("c"), [`${hub}/a/b/manifests/1.2.3`]: sha("b"),
    "ghcr.io/v2/me/app/manifests/latest": 403, "ghcr.io/v2/me/gone/manifests/latest": 404,
    [`${hub}/a/limit/manifests/latest`]: 429,
  }, { buildx: { "ghcr.io/me/app": sha("f") } });
  const { ok, images } = await checkImages({ docker, request });
  expect(ok).toBe(true);
  const by = Object.fromEntries(images.map((i) => [i.name, i]));
  expect(Object.fromEntries(images.map((i) => [i.name, i.reason ?? i.status]))).toEqual({
    old: "newer", fine: "current", twin: "current", mine: "newer", gone: "private", local: "local",
    pinned: "pinned", limit: "rate_limit", down: "network", lost: "no_image", nameless: "no_name",
  });
  expect(by.fine.fixed).toBe(true);
  expect(by.old).toEqual({ id: id(1), name: "old", project: "p", status: "newer", fixed: false, newest: "c".repeat(16) });
  expect(by.down.project).toBe("");
  // The same image is asked for once, only with HEAD, and never pulled
  expect(asked.filter(([, url]) => url.includes("library/nginx"))).toHaveLength(2);
  expect(asked.every(([method, url]) => method === "HEAD" || url.startsWith("https://auth.test/"))).toBe(true);
  const allowed = new Set(["ps", "inspect", "image", "buildx"]);
  expect(used.every(([command]) => allowed.has(command))).toBe(true);
  expect(used.some((args) => args.includes("pull"))).toBe(false);
});

test("stops asking after a while, and says when Docker can't be reached", async () => {
  const { docker, request } = house([["a", "nginx", sha("a")]], {});
  let time = 0;
  const { images } = await checkImages({ docker, request, now: () => (time += 50_000), limit: 40_000 });
  expect(images[0].reason).toBe("too_slow");
  expect(await checkImages({ docker: async () => ({ ok: false, out: "", reason: "no_permission" }), request }))
    .toEqual({ ok: false, reason: "no_permission" });
});
