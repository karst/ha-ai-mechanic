import { expect, test } from "bun:test";
import { changeSetting, readSettings } from "../linux/compose-edit.mjs";

const FILE = `# My infra
x-common: &common
  restart: unless-stopped

services:
  # Tunnel
  cloudflared:
    container_name: cloudflared
    image: cloudflare/cloudflared:latest  # keep me
    restart: unless-stopped
    command: tunnel --no-autoupdate run --token SECRET
    environment:
      - TUNNEL_TOKEN=\${TUNNEL_TOKEN}
      - PASSWORD=SECRET

  glances:
    image: nicolargo/glances
    network_mode: "host"  # metrics
    environment:
    - GLANCES_OPT=-w
    - "TZ=Europe/Amsterdam"  # here

  jellyfin:
    image: "registry.local:5000/jellyfin/jellyfin:10.10"
    environment:
      TZ: Europe/Berlin
      KEY: SECRET
    deploy:
      resources:
        limits:
          memory: 4g
          cpus: "2"
    healthcheck:
      test: curl SECRET
      interval: 30s
    volumes:
      - ./a:/b

  immich:
    image: ghcr.io/immich-app/immich-server:\${IMMICH_VERSION:-release}
    env_file: .env

  digest:
    image: redis:8@sha256:${"a".repeat(64)}
    healthcheck:
      disable: true

  merged:
    <<: *common
    image: x/y:1
  homeassistant:
    image: ghcr.io/home-assistant/home-assistant:stable
  flow: {image: "a/b:1", restart: always}

networks:
  image:
    name: trap
`;
const change = (service, setting, old, value, text = FILE) => changeSetting(text, service, setting, old, value);
const diff = (after, before = FILE) => {
  const [a, b] = [before.split("\n"), after.split("\n")];
  return { gone: a.filter((l) => !b.includes(l)), added: b.filter((l) => !a.includes(l)) };
};

test("shows only safe settings", () => {
  const seen = readSettings(FILE);
  expect(JSON.stringify(seen)).not.toMatch(/SECRET|TOKEN|PASSWORD|volumes|host/);
  expect(seen.cloudflared).toEqual({ version: "latest", restart: "unless-stopped", memory: "not set", cpus: "not set", timezone: "not set", healthcheck: "not set" });
  expect(seen.jellyfin).toMatchObject({ version: "10.10", memory: "4g", cpus: "2", timezone: "Europe/Berlin", healthcheck: "on" });
  expect(seen.glances).toMatchObject({ version: "not set", timezone: "Europe/Amsterdam" });
  expect(seen.immich.version).toBe("(from a variable)");
  expect(seen.digest).toMatchObject({ version: "pinned by digest", healthcheck: "off" });
  const odd = readSettings('services:\n  a:\n    image: "x SECRET"\n    restart: SECRET y\n    mem_limit: SECRET\n    environment: ["TZ=SECRET x"]\n');
  expect(JSON.stringify(odd)).not.toContain("SECRET");
});

test("changes one line and keeps comments", () => {
  expect(diff(change("cloudflared", "version", "latest", "2026.12.1"))).toEqual({
    gone: ["    image: cloudflare/cloudflared:latest  # keep me"],
    added: ["    image: cloudflare/cloudflared:2026.12.1  # keep me"],
  });
  expect(diff(change("glances", "version", "not set", "4.5.10")).added).toEqual(["    image: nicolargo/glances:4.5.10"]);
  expect(diff(change("jellyfin", "version", "10.10", "10.11.4")).added).toEqual(["    image: registry.local:5000/jellyfin/jellyfin:10.11.4"]);
  expect(diff(change("immich", "version", "(from a variable)", "v2.1")).added).toEqual(["    image: ghcr.io/immich-app/immich-server:v2.1"]);
  expect(diff(change("digest", "version", "pinned by digest", "8.2")).added).toEqual(["    image: redis:8.2"]);
  expect(diff(change("cloudflared", "restart", "unless-stopped", "no"))).toEqual({ gone: ["    restart: unless-stopped"], added: ['    restart: "no"'] });
  expect(diff(change("glances", "restart", "not set", "always")).added).toEqual(["    restart: always"]);
  expect(diff(change("cloudflared", "memory", "not set", "256m")).added).toEqual(["    mem_limit: 256m"]);
  expect(diff(change("jellyfin", "memory", "4g", "2g")).added).toEqual(["          memory: 2g"]);
  expect(diff(change("jellyfin", "cpus", "2", "1.5")).added).toEqual(['          cpus: "1.5"']);
  expect(diff(change("glances", "timezone", "Europe/Amsterdam", "Etc/UTC")).added).toEqual(['    - "TZ=Etc/UTC"  # here']);
  expect(diff(change("cloudflared", "timezone", "not set", "Europe/Amsterdam")).added).toEqual(["      - TZ=Europe/Amsterdam"]);
  expect(diff(change("jellyfin", "timezone", "Europe/Berlin", "Europe/Amsterdam")).added).toEqual(["      TZ: Europe/Amsterdam"]);
  expect(diff(change("immich", "timezone", "not set", "Europe/Amsterdam")).added).toEqual(["    environment:", "      - TZ=Europe/Amsterdam"].filter((l) => !FILE.split("\n").includes(l)));
  expect(diff(change("jellyfin", "healthcheck", "on", "off")).gone).toEqual([]);
  expect(change("digest", "healthcheck", "off", "on")).not.toContain("disable");
});

test("keeps Windows line endings, and going back gives the same file", () => {
  const windows = FILE.replaceAll("\n", "\r\n");
  const there = change("cloudflared", "version", "latest", "1.0", windows);
  expect(there.replaceAll("\r\n", "")).not.toContain("\n");
  expect(change("cloudflared", "version", "1.0", "latest", there)).toBe(windows);
});

test.each([
  ["cloudflared", "volumes", "not set", "/:/x", "not_allowed"],
  ["cloudflared", "__proto__", "x", "y", "not_allowed"],
  ["cloudflared", "version", "latest", "1\n    privileged: true", "not_allowed"],
  ["cloudflared", "version", "latest", "1 # x", "not_allowed"],
  ["cloudflared", "version", "latest", "1@sha256:x", "not_allowed"],
  ["cloudflared", "version", "latest", "${X}", "not_allowed"],
  ["cloudflared", "version", "latest", "../../evil:1", "not_allowed"],
  ["cloudflared", "memory", "not set", "6m", "not_allowed"],
  ["cloudflared", "cpus", "not set", "0", "not_allowed"],
  ["cloudflared", "version", "1.0", "2.0", "old_differs"],
  ["homeassistant", "version", "stable", "1", "not_allowed"],
  ["nope", "version", "latest", "1", "no_service"],
  ["constructor", "version", "latest", "1", "no_service"],
  ["glances", "healthcheck", "not set", "on", "no_healthcheck"],
  ["flow", "version", "1", "2", "too_complex"],
])("refuses %s %s %s -> %j", (service, setting, old, value, reason) => {
  expect(() => change(service, setting, old, value)).toThrow(reason);
});

test("refuses a file where the text and the meaning differ", () => {
  const alias = "services:\n  a: &a\n    image: x/a:1\n  b: *a\n";
  expect(() => change("b", "version", "1", "2", alias)).toThrow("too_complex");
  expect(() => change("a", "version", "1", "2", alias)).toThrow("too_complex"); // would change b too
  const shared = "x: &env\n  TZ: Etc/UTC\nservices:\n  a:\n    image: x/a:1\n    environment: *env\n";
  expect(() => change("a", "timezone", "Etc/UTC", "Europe/Paris", shared)).toThrow("too_complex");
  expect(() => change("a", "version", "1", "2", "services: [")).toThrow("too_complex");
  expect(() => change("a", "version", "1", "2", "a: 1\n")).toThrow("no_service");
  const block = 'services:\n  a:\n    command: |\n      image: x/a:1\n    image: >-\n      x/a:1\n';
  expect(() => change("a", "version", "1", "2", block)).toThrow("too_complex");
});
