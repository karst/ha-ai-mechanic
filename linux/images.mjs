// Finds out which running containers have a newer image in their registry.
// Nothing is downloaded, started or changed: a registry only gets the question
// which version a name points to now. Of each container only the fields below are
// read, never its settings, and logins for registries stay with Docker itself.
const ACCEPT = [
  "application/vnd.oci.image.index.v1+json",
  "application/vnd.docker.distribution.manifest.list.v2+json",
  "application/vnd.oci.image.manifest.v1+json",
  "application/vnd.docker.distribution.manifest.v2+json",
].join(", ");
const DIGEST = /^sha256:[0-9a-f]{64}$/;
const AT_ONCE = 6;
const FIELDS = '{{.Id}}|{{.Name}}|{{.Image}}|{{.Config.Image}}|{{index .Config.Labels "com.docker.compose.project"}}';

// Splits a name such as ghcr.io/me/app:1.2 in its parts.
export function parseImage(text) {
  const [name, digest] = text.split("@");
  if (/^(sha256:)?[0-9a-f]{12,64}$/.test(name)) return undefined;
  const parts = name.split("/");
  const own = parts.length > 1 && (/[.:]/.test(parts[0]) || parts[0] === "localhost");
  let host = own ? parts.shift() : "docker.io";
  const last = parts.pop();
  const [base, tag = "latest"] = last.split(":");
  parts.push(base);
  if (["docker.io", "index.docker.io"].includes(host)) {
    host = "registry-1.docker.io";
    if (parts.length === 1) parts.unshift("library");
  }
  const path = parts.join("/");
  if (!/^[a-z0-9]([a-z0-9.-]*[a-z0-9])?(:\d+)?$/i.test(host) || !/^[a-z0-9]+([._/-]+[a-z0-9]+)*$/.test(path)) return undefined;
  if (!/^\w[\w.-]{0,127}$/.test(tag)) return undefined;
  return { host, path, tag, digest };
}

async function token(request, header, signal) {
  const part = (name) => new RegExp(`${name}="([^"]*)"`, "i").exec(header)?.[1];
  const realm = part("realm");
  if (!/^bearer /i.test(header) || !realm?.startsWith("https://")) return undefined;
  const url = new URL(realm);
  for (const name of ["service", "scope"]) if (part(name)) url.searchParams.set(name, part(name));
  const answer = await request(String(url), { signal });
  if (!answer.ok) return undefined;
  const found = await answer.json();
  return found.token ?? found.access_token;
}

// Asks a registry what a tag points to now, without an account.
async function ask(request, { host, path, tag }) {
  const url = `https://${host}/v2/${path}/manifests/${tag}`;
  const signal = AbortSignal.timeout(12_000);
  const head = (more) => request(url, { method: "HEAD", headers: { Accept: ACCEPT, ...more }, signal });
  let answer = await head({});
  if (answer.status === 401) {
    const key = await token(request, answer.headers.get("www-authenticate") ?? "", signal);
    if (key) answer = await head({ Authorization: `Bearer ${key}` });
  }
  if (answer.status === 429) return { reason: "rate_limit" };
  if ([401, 403, 404].includes(answer.status)) return { reason: "private" };
  const digest = answer.headers.get("docker-content-digest") ?? "";
  return answer.ok && DIGEST.test(digest) ? { digest } : { reason: "network" };
}

async function newest(text, image, docker, request) {
  let found;
  try {
    found = await ask(request, image);
  } catch {
    found = { reason: "network" };
  }
  if (found.digest || found.reason === "rate_limit") return found;
  // Perhaps a private one: Docker can use the login that the user gave it.
  const { ok, out } = await docker(
    ["buildx", "imagetools", "inspect", text, "--format", "{{json .Manifest}}"], undefined, 0.3,
  );
  try {
    const digest = ok ? JSON.parse(out).digest : "";
    if (DIGEST.test(digest)) return { digest };
  } catch { /* not what was expected */ }
  return found;
}

export async function checkImages({ docker, request = fetch, now = Date.now, limit = 60_000 }) {
  const start = now();
  const running = await docker(["ps", "-q", "--no-trunc"]);
  if (!running.ok) return { ok: false, reason: running.reason };
  const ids = running.out.split("\n").filter((id) => /^[0-9a-f]{64}$/.test(id));
  if (!ids.length) return { ok: true, images: [] };
  // One that is gone by now gives an error, but the others are still listed.
  const { out } = await docker(["inspect", "--type", "container", "--format", FIELDS, ...ids]);
  const found = out.split("\n").map((line) => line.split("|")).filter((parts) => parts.length === 5)
    .map(([id, name, imageId, text, project]) => ({
      id, name: name.replace(/^\//, ""), imageId, text, project: /^[\w.-]+$/.test(project) ? project : "",
    }));
  const own = new Map();
  const imageIds = [...new Set(found.map((c) => c.imageId))].filter((id) => DIGEST.test(id));
  if (imageIds.length) {
    const list = await docker(["image", "inspect", "--format", "{{.Id}}|{{json .RepoDigests}}", ...imageIds]);
    for (const line of list.out.split("\n")) {
      const at = line.indexOf("|");
      try {
        own.set(line.slice(0, at), (JSON.parse(line.slice(at + 1)) ?? []).map((d) => d.split("@")[1]));
      } catch { /* an empty line */ }
    }
  }

  const asked = new Map();
  const result = new Array(found.length);
  let next = 0;
  async function worker() {
    while (next < found.length) {
      const index = next;
      next += 1;
      const { id, name, project, text, imageId } = found[index];
      const image = parseImage(text);
      const item = { id, name, project, status: "unknown" };
      result[index] = item;
      if (image?.digest) item.status = "pinned";
      else if (!image) item.reason = "no_name";
      else if (!own.has(imageId)) item.reason = "no_image";
      else if (!own.get(imageId).length) item.status = "local";
      else if (now() - start > limit && !asked.has(text)) item.reason = "too_slow";
      else {
        item.fixed = /^v?\d+(\.\d+)+/.test(image.tag);
        if (!asked.has(text)) asked.set(text, newest(text, image, docker, request));
        const { digest, reason } = await asked.get(text);
        if (digest) {
          item.status = own.get(imageId).includes(digest) ? "current" : "newer";
          item.newest = digest.slice(7, 23);
        } else item.reason = reason;
      }
    }
  }
  await Promise.all(Array.from({ length: AT_ONCE }, worker));
  return { ok: true, images: result };
}
