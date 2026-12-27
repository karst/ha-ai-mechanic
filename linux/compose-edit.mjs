// Changes one safe setting in the text of a compose file, and proves that
// nothing else is different. Knows nothing about Docker or the network.

export class Refused extends Error {}
const refuse = (reason) => {
  throw new Refused(reason);
};

export const SETTINGS = {
  version: /^\w[\w.-]{0,127}$/,
  restart: /^(no|always|unless-stopped|on-failure(:\d{1,2})?)$/,
  memory: /^[1-9]\d{0,5}(\.\d{1,2})?[mgMG]$/,
  cpus: /^([1-9]\d?|0)(\.\d{1,2})?$/,
  timezone: /^[A-Z][A-Za-z_]*(\/[A-Z][A-Za-z_+-]*\d{0,2}){0,2}$/,
  healthcheck: /^(on|off)$/,
};
const NOT_SET = "not set";
const VARIABLE = "(from a variable)";
const OTHER = "(something else)";
const PROTECTED = /(^|[/-])home-?assistant([:@]|$)|socket-?proxy|docker-?proxy/i;
// repository, then :version and/or @digest
const IMAGE = /^((?:[\w.-]+(?::\d+)?\/)?[\w./-]+?)(?::([^@/]+|\$\{[^}]*\}))?(?:@(sha256:[0-9a-f]{64}))?$/;

function parse(text) {
  const yaml = globalThis.Bun?.YAML;
  if (!yaml) refuse("old_bun");
  let data;
  try {
    data = yaml.parse(text);
  } catch {
    refuse("too_complex");
  }
  if (!data || typeof data !== "object" || !data.services) refuse("no_service");
  return data;
}

const isMap = (value) => value && typeof value === "object" && !Array.isArray(value);

function show(setting, value) {
  if (value === undefined || value === null) return NOT_SET;
  const text = String(value);
  if (text.includes("$")) return VARIABLE;
  return SETTINGS[setting].test(text) ? text : OTHER;
}

function limits(service) {
  const found = service.deploy?.resources?.limits;
  return isMap(found) ? found : {};
}

function timezone(environment) {
  if (Array.isArray(environment)) {
    const line = environment.find((item) => String(item).startsWith("TZ="));
    return line === undefined ? undefined : String(line).slice(3);
  }
  return isMap(environment) ? environment.TZ : undefined;
}

// Returns only the settings from the list above, and only if they look normal.
function safe(service) {
  const image = IMAGE.exec(String(service.image ?? ""));
  let version = OTHER;
  if (image) version = image[3] ? "pinned by digest" : show("version", image[2]);
  const check = service.healthcheck;
  return {
    version: service.image === undefined ? NOT_SET : version,
    restart: service.restart === false ? "no" : show("restart", service.restart),
    memory: show("memory", limits(service).memory ?? service.mem_limit),
    cpus: show("cpus", limits(service).cpus ?? service.cpus),
    timezone: show("timezone", timezone(service.environment)),
    healthcheck: isMap(check) ? (check.disable === true ? "off" : "on") : NOT_SET,
  };
}

export function readSettings(text) {
  const { services } = parse(text);
  return Object.fromEntries(
    Object.entries(services)
      .filter(([, service]) => isMap(service))
      .map(([name, service]) => [name, safe(service)]),
  );
}

// Finding places in the text

const indentOf = (line) => line.length - line.trimStart().length;
const isContent = (line) => line.trim() !== "" && !line.trimStart().startsWith("#");
const escape = (text) => text.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");

// Finds a key directly inside the lines from start to end.
function find(lines, start, end, key) {
  let first = start;
  while (first < end && !isContent(lines[first])) first += 1;
  if (first >= end) return null;
  const indent = indentOf(lines[first]);
  const pattern = new RegExp(`^\\s{${indent}}(["']?)${escape(key)}\\1\\s*:(?=\\s|$)(.*)$`);
  for (let at = first; at < end; at += 1) {
    const match = pattern.exec(lines[at]);
    if (!match || !isContent(lines[at])) continue;
    let last = at;
    for (let next = at + 1; next < end; next += 1) {
      if (!isContent(lines[next])) continue;
      const deeper = indentOf(lines[next]) > indent;
      const listItem = indentOf(lines[next]) === indent && lines[next].trimStart().startsWith("- ");
      if (!deeper && !listItem) break;
      last = next;
    }
    return { at, start: at + 1, end: last + 1, indent, rest: match[2] };
  }
  return null;
}

function childIndent(lines, place) {
  for (let at = place.start; at < place.end; at += 1) {
    if (isContent(lines[at])) return indentOf(lines[at]);
  }
  return place.indent + 2;
}

// Replaces the value on one line, and keeps the comment behind it.
function setValue(lines, place, value) {
  const [, , comment = ""] = /^(.*?)(\s+#.*)?$/.exec(place.rest);
  const old = place.rest.slice(0, place.rest.length - comment.length).trim();
  if (place.end > place.at + 1 || /^[&*|>{[!]/.test(old)) refuse("too_complex");
  const head = lines[place.at].slice(0, lines[place.at].length - place.rest.length);
  lines[place.at] = `${head} ${value}${comment}`;
}

function setChild(lines, parent, key, value, after) {
  const place = find(lines, parent.start, parent.end, key);
  if (place) {
    setValue(lines, place, value);
    return;
  }
  const sibling = after && find(lines, parent.start, parent.end, after);
  const at = sibling ? sibling.end : parent.start;
  lines.splice(at, 0, `${" ".repeat(childIndent(lines, parent))}${key}: ${value}`);
}

const plain = (place) => /^\s*(#.*)?$/.test(place.rest); // a block, not {a: b} or *link

function editTimezone(lines, service, value) {
  const place = find(lines, service.start, service.end, "environment");
  if (!place) {
    const indent = " ".repeat(childIndent(lines, service));
    const at = find(lines, service.start, service.end, "image")?.end ?? service.start;
    lines.splice(at, 0, `${indent}environment:`, `${indent}  - TZ=${value}`);
    return;
  }
  if (!plain(place)) refuse("too_complex");
  const list = lines.slice(place.start, place.end).find(isContent)?.trimStart().startsWith("-");
  if (!list) {
    setChild(lines, place, "TZ", value);
    return;
  }
  for (let at = place.start; at < place.end; at += 1) {
    const match = /^(\s*-\s+)(["']?)TZ=[^"'#]*?\2(\s+#.*)?$/.exec(lines[at]);
    if (match) {
      lines[at] = `${match[1]}${match[2]}TZ=${value}${match[2]}${match[3] ?? ""}`;
      return;
    }
  }
  const indent = " ".repeat(childIndent(lines, place));
  lines.splice(place.end, 0, `${indent}- TZ=${value}`);
}

function editHealthcheck(lines, service, value) {
  const place = find(lines, service.start, service.end, "healthcheck");
  if (value === "off") {
    if (!place) {
      const indent = " ".repeat(childIndent(lines, service));
      const at = find(lines, service.start, service.end, "image")?.end ?? service.start;
      lines.splice(at, 0, `${indent}healthcheck:`, `${indent}  disable: true`);
    } else {
      if (!plain(place)) refuse("too_complex");
      setChild(lines, place, "disable", "true");
    }
    return;
  }
  if (!place || !plain(place)) refuse(place ? "too_complex" : "no_healthcheck");
  const disable = find(lines, place.start, place.end, "disable");
  if (!disable) refuse("too_complex");
  const only = lines.slice(place.start, place.end).filter(isContent).length === 1;
  if (only) lines.splice(place.at, 1 + disable.at - place.at);
  else lines.splice(disable.at, 1);
}

// What the file should mean after the change, worked out separately.
function expected(data, name, setting, value) {
  const wanted = structuredClone(data);
  const service = wanted.services[name];
  if (setting === "version") service.image = `${IMAGE.exec(service.image)[1]}:${value}`;
  if (setting === "restart") service.restart = value;
  if (setting === "memory" || setting === "cpus") {
    const own = limits(service);
    if (own[setting] !== undefined) own[setting] = value;
    else service[setting === "memory" ? "mem_limit" : "cpus"] = value;
  }
  if (setting === "timezone") {
    if (Array.isArray(service.environment)) {
      const at = service.environment.findIndex((item) => String(item).startsWith("TZ="));
      if (at >= 0) service.environment[at] = `TZ=${value}`;
      else service.environment.push(`TZ=${value}`);
    } else if (isMap(service.environment)) service.environment.TZ = value;
    else service.environment = [`TZ=${value}`];
  }
  if (setting === "healthcheck") {
    if (value === "off") service.healthcheck = { ...service.healthcheck, disable: true };
    else {
      delete service.healthcheck.disable;
      if (Object.keys(service.healthcheck).length === 0) delete service.healthcheck;
    }
  }
  return wanted;
}

// Same text for the same meaning, whatever the order of the keys.
function meaning(value) {
  if (Array.isArray(value)) return `[${value.map(meaning).join()}]`;
  if (isMap(value)) {
    const keys = Object.keys(value).sort();
    return `{${keys.map((key) => `${JSON.stringify(key)}:${meaning(value[key])}`).join()}}`;
  }
  return JSON.stringify(typeof value === "number" ? String(value) : value);
}

export function changeSetting(text, name, setting, old, value) {
  if (!Object.hasOwn(SETTINGS, setting) || !SETTINGS[setting].test(value)) refuse("not_allowed");
  if (setting === "cpus" && Number(value) < 0.05) refuse("not_allowed");
  if (setting === "memory" && Number.parseFloat(value) * (/g/i.test(value) ? 1024 : 1) < 32) {
    refuse("not_allowed"); // it couldn't even start
  }
  const data = parse(text);
  if (!Object.hasOwn(data.services, name) || !isMap(data.services[name])) refuse("no_service");
  const now = data.services[name];
  if (PROTECTED.test(String(now.image ?? "")) || PROTECTED.test(name)) refuse("not_allowed");
  if (safe(now)[setting] !== old) refuse("old_differs");

  const windows = text.includes("\r\n");
  const lines = text.replaceAll("\r\n", "\n").split("\n");
  const services = find(lines, 0, lines.length, "services");
  const service = services && find(lines, services.start, services.end, name);
  if (!service || !plain(service)) refuse("too_complex");

  if (setting === "version") {
    const image = IMAGE.exec(String(now.image ?? ""));
    const place = find(lines, service.start, service.end, "image");
    if (!image || !place) refuse("too_complex");
    setValue(lines, place, `${image[1]}:${value}`);
  } else if (setting === "restart") {
    setChild(lines, service, "restart", value === "no" ? '"no"' : value, "image");
  } else if (setting === "memory" || setting === "cpus") {
    if (limits(now)[setting] === undefined) {
      setChild(lines, service, setting === "memory" ? "mem_limit" : "cpus", value, "image");
    } else {
      let place = service;
      for (const key of ["deploy", "resources", "limits"]) {
        place = find(lines, place.start, place.end, key);
        if (!place || !plain(place)) refuse("too_complex");
      }
      setChild(lines, place, setting, setting === "cpus" ? `"${value}"` : value);
    }
  } else if (setting === "timezone") editTimezone(lines, service, value);
  else editHealthcheck(lines, service, value);

  const result = lines.join(windows ? "\r\n" : "\n");
  if (meaning(parse(result)) !== meaning(expected(data, name, setting, value))) {
    refuse("too_complex");
  }
  return result;
}
