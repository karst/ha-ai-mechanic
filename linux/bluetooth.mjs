// Looks at the Bluetooth hardware of this machine, to find out why it doesn't
// work. Only reads: fixed files and fixed commands, nothing is changed. Lines from
// the log are only passed on if they are about Bluetooth or USB trouble, without
// addresses, serial numbers or names of devices that were connected.
import { spawn } from "node:child_process";
import { existsSync, readFileSync, readdirSync, readlinkSync } from "node:fs";
import { basename, join } from "node:path";
import { createInterface } from "node:readline";

const MAX_LINES = 40;
const MODULES = /^(btusb|btrtl|btintel|btintel_pcie|btmtk|btbcm|btqca|ath3k|hci_uart|bluetooth|rfkill)$/;
const ABOUT = /\bbluetooth\b|\bbt(usb|rtl|intel|mtk|bcm|qca)|\bhci\d|\brtl_bt\/|\bibt-|rfkill/i;
const USB_TROUBLE = /^(usb|hub|xhci_hcd) .*(error|fail|unable|not accepting|disconnect|over-?current|not responding|timed? ?out|died|cannot|can't)/i;
const TROUBLE = /error|fail|unable|timed? ?out|not found|missing|unexpected|invalid|denied|died|cannot|can't|blocked/i;
const FIRMWARE = /\b((?:rtl_bt|intel|mediatek|brcm|qca|ar3k)\/[\w./-]+\.\w+)/g;

// Runs a fixed command and keeps the lines that `keep` returns something for.
function execute(command, args, keep = (line) => line) {
  const env = { PATH: process.env.PATH, LC_ALL: "C" };
  for (const name of ["XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS"]) {
    if (process.env[name]) env[name] = process.env[name];
  }
  return new Promise((resolve) => {
    const lines = [];
    let child;
    try {
      child = spawn(command, args, { env, stdio: ["ignore", "pipe", "ignore"] });
    } catch {
      resolve({ ok: false, lines });
      return;
    }
    const timer = setTimeout(() => child.kill(), 15_000);
    const reader = createInterface({ input: child.stdout });
    let code = null;
    let left = 2;
    const done = () => {
      left -= 1;
      if (left) return;
      clearTimeout(timer);
      resolve({ ok: code === 0, lines });
    };
    reader.on("line", (line) => {
      const kept = keep(line);
      if (kept !== undefined && kept !== null) lines.push(kept);
    });
    reader.on("close", done);
    child.on("error", () => { code = -1; left = 1; reader.close(); done(); });
    child.on("close", (value) => { code = value; done(); });
  });
}

const read = (...path) => {
  try {
    return readFileSync(join(...path), "utf8").trim();
  } catch {
    return "";
  }
};
const list = (...path) => {
  try {
    return readdirSync(join(...path)).sort();
  } catch {
    return [];
  }
};
const link = (...path) => {
  try {
    return basename(readlinkSync(join(...path)));
  } catch {
    return "";
  }
};

export function clean(text) {
  return String(text)
    .replace(/\b[0-9a-f]{2}([:_-][0-9a-f]{2}){5}\b/gi, "(address)")
    .replace(/\b\d{1,3}(\.\d{1,3}){3}\b(?!\/)/g, "(ip)")
    .replace(/(["'“‘]).*?["'”’]/g, "(name)")
    .replace(/\/(home|root|Users)\/\S+/g, "(path)")
    .replace(/[^\x20-\x7e]/g, " ")
    .trim()
    .slice(0, 200);
}

function usbDevices(root) {
  const base = join(root, "sys/bus/usb/devices");
  const found = [];
  for (const port of list(base).filter((name) => /^\d+-[\d.]+$/.test(name))) {
    const parts = list(base, port).filter((name) => name.startsWith(`${port}:`));
    const radio = parts.filter((part) => read(base, port, part, "bInterfaceClass") === "e0"
      && read(base, port, part, "bInterfaceSubClass") === "01"
      && read(base, port, part, "bInterfaceProtocol") === "01");
    if (!radio.length && read(base, port, "bDeviceClass") !== "e0") continue;
    found.push({
      port,
      id: `${read(base, port, "idVendor")}:${read(base, port, "idProduct")}`,
      maker: clean(read(base, port, "manufacturer")),
      product: clean(read(base, port, "product")),
      driver: radio.map((part) => link(base, port, part, "driver")).find(Boolean) ?? "none",
    });
  }
  return found;
}

async function property(run, adapter, name) {
  const { ok, lines } = await run("busctl", [
    "--timeout=3", "get-property", "org.bluez", `/org/bluez/${adapter}`, "org.bluez.Adapter1", name,
  ]);
  return ok ? (lines[0] ?? "").replace(/^\w+ /, "").replaceAll('"', "") : undefined;
}

async function adapters(root, run) {
  const base = join(root, "sys/class/bluetooth");
  const found = [];
  for (const name of list(base).filter((entry) => /^hci\d+$/.test(entry))) {
    const blocks = list(base, name).filter((entry) => /^rfkill\d+$/.test(entry));
    const on = (file) => blocks.some((entry) => read(base, name, entry, file) === "1");
    const powered = await property(run, name, "Powered");
    const address = await property(run, name, "Address");
    found.push({
      name,
      port: link(base, name, "device").split(":")[0],
      driver: link(base, name, "device/driver") || "unknown",
      blocked_by_software: on("soft"),
      blocked_by_switch: on("hard"),
      seen_by_bluetooth_service: powered !== undefined,
      powered: powered === undefined ? "unknown" : powered === "true" ? "on" : "off",
      // Without its firmware, an adapter often has no address of its own.
      has_address: address === undefined ? "unknown" : /[1-9a-f]/i.test(address) ? "yes" : "no",
    });
  }
  return found;
}

function wanted(message, ports) {
  if (/serial ?number/i.test(message)) return false;
  return ABOUT.test(message) || USB_TROUBLE.test(message)
    || ports.some((port) => message.startsWith(`usb ${port}:`));
}

// The same message again only raises its count.
function collect(ports) {
  const found = new Map();
  let total = 0;
  return {
    add(message, seconds) {
      total += 1;
      if (!wanted(message, ports)) return;
      const text = clean(message);
      const at = seconds ? new Date(seconds * 1000).toISOString().slice(0, 16) + "Z" : "";
      const known = found.get(text);
      if (known) Object.assign(known, { times: known.times + 1, last: at });
      else found.set(text, { text, times: 1, first: at, last: at });
    },
    get total() { return total; },
    result() {
      const all = [...found.values()];
      if (all.length <= MAX_LINES) return all;
      const bad = all.filter((line) => TROUBLE.test(line.text)).slice(-MAX_LINES);
      const rest = all.filter((line) => !TROUBLE.test(line.text));
      const room = MAX_LINES - bad.length;
      const keep = new Set([...bad, ...(room ? rest.slice(-room) : [])]);
      return all.filter((line) => keep.has(line));
    },
  };
}

async function kernelLog(root, run, ports) {
  const log = collect(ports);
  await run("journalctl", ["-k", "-b", "--no-pager", "-q", "-o", "json", "--output-fields=MESSAGE"], (line) => {
    try {
      const entry = JSON.parse(line);
      if (typeof entry.MESSAGE === "string") {
        log.add(entry.MESSAGE, Number(entry.__REALTIME_TIMESTAMP) / 1e6);
      }
    } catch { /* not a log line */ }
  });
  if (!log.total) {
    const boot = Number(/^btime (\d+)/m.exec(read(root, "proc/stat"))?.[1] ?? 0);
    await run("dmesg", ["--color=never"], (line) => {
      const parts = /^\[\s*(\d+)\.\d+\] (.*)/.exec(line);
      if (parts) log.add(parts[2], boot && boot + Number(parts[1]));
    });
  }
  return { readable: log.total > 0, lines: log.result() };
}

async function serviceLog(run) {
  const log = collect([]);
  await run("journalctl", ["-u", "bluetooth", "-b", "--no-pager", "-q", "-o", "json", "--output-fields=MESSAGE"], (line) => {
    try {
      const entry = JSON.parse(line);
      const text = entry.MESSAGE;
      if (typeof text === "string" && TROUBLE.test(text)) {
        log.add(`bluetooth: ${text}`, Number(entry.__REALTIME_TIMESTAMP) / 1e6);
      }
    } catch { /* not a log line */ }
  });
  return log.result().slice(-10);
}

export async function readBluetooth({ root = "/", run = execute } = {}) {
  const usb = usbDevices(root);
  const found = await adapters(root, run);
  const ports = [...new Set([...usb, ...found].map((device) => device.port).filter(Boolean))];
  const [kernel, service, state, enabled, version, virtual] = await Promise.all([
    kernelLog(root, run, ports),
    serviceLog(run),
    run("systemctl", ["is-active", "bluetooth"]),
    run("systemctl", ["is-enabled", "bluetooth"]),
    run("bluetoothctl", ["--version"]),
    run("systemd-detect-virt", []),
  ]);
  const word = (result) => (/^[a-z-]+$/.test(result.lines[0] ?? "") ? result.lines[0] : "unknown");
  const names = new Set(kernel.lines.flatMap((line) => [...line.text.matchAll(FIRMWARE)].map((m) => m[1])));
  if (usb.some((device) => device.id === "2357:0604")) names.add("rtl_bt/rtl8761bu_fw.bin"); // UB500
  const present = (name) => ["", ".zst", ".xz"].some((end) =>
    ["lib/firmware/updates", "lib/firmware", "usr/lib/firmware"].some((folder) =>
      existsSync(join(root, folder, name + end))));
  return {
    system: {
      name: clean(/^PRETTY_NAME="?([^"\n]*)/m.exec(read(root, "etc/os-release"))?.[1] ?? ""),
      kernel: clean(read(root, "proc/sys/kernel/osrelease")),
      virtual_machine: word(virtual),
      up_hours: Math.round(Number(read(root, "proc/uptime").split(" ")[0]) / 360) / 10 || 0,
    },
    usb,
    adapters: found,
    modules: read(root, "proc/modules").split("\n").map((line) => line.split(" ")[0])
      .filter((name) => MODULES.test(name)).sort(),
    service: {
      state: word(state),
      starts_at_boot: word(enabled),
      version: /\d+\.\d+/.exec(version.lines[0] ?? "")?.[0] ?? "unknown",
    },
    firmware: [...names].slice(0, 12).filter((name) => !name.includes(".."))
      .map((name) => ({ name, present: present(name) })),
    log_readable: kernel.readable,
    log: kernel.lines,
    service_log: service,
  };
}
