import { expect, test } from "bun:test";
import { mkdirSync, mkdtempSync, symlinkSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { dirname, join } from "node:path";
import { readBluetooth } from "../linux/bluetooth.mjs";

function machine(files, links = {}) {
  const root = mkdtempSync(join(tmpdir(), "bt-"));
  for (const [path, text] of Object.entries(files)) {
    mkdirSync(dirname(join(root, path)), { recursive: true });
    writeFileSync(join(root, path), text);
  }
  for (const [path, target] of Object.entries(links)) {
    mkdirSync(dirname(join(root, path)), { recursive: true });
    symlinkSync(target, join(root, path));
  }
  return root;
}

const usb = (port, id, extra = {}) => {
  const base = `sys/bus/usb/devices/${port}`;
  const [vendor, product] = id.split(":");
  return {
    [`${base}/idVendor`]: `${vendor}\n`, [`${base}/idProduct`]: `${product}\n`, [`${base}/bDeviceClass`]: "e0\n",
    [`${base}/serial`]: "SECRETSERIAL", [`${base}/${port}:1.0/bInterfaceClass`]: "e0\n",
    [`${base}/${port}:1.0/bInterfaceSubClass`]: "01\n", [`${base}/${port}:1.0/bInterfaceProtocol`]: "01\n", ...extra,
  };
};
const entry = (text, n = 0) => JSON.stringify({ MESSAGE: text, __REALTIME_TIMESTAMP: String((1798440000 + n) * 1e6) });

// Answers commands like the real ones would, and notes which were used.
function commands(answers, used = []) {
  return async (command, args, keep = (line) => line) => {
    const line = [command, ...args].join(" ");
    used.push(line);
    const key = Object.keys(answers).find((start) => line.includes(start));
    const lines = key ? answers[key] : [];
    return { ok: key !== undefined, lines: lines.map(keep).filter((l) => l !== undefined && l !== null) };
  };
}

test("missing firmware for a UB500, and a blocked built-in adapter", async () => {
  const root = machine({
    ...usb("1-3", "2357:0604", { "sys/bus/usb/devices/1-3/product": "TP-Link Bluetooth USB Adapter\n" }),
    ...usb("1-10", "8087:0033"),
    "sys/bus/usb/devices/1-4/idVendor": "SECRET", "sys/bus/usb/devices/1-4/bDeviceClass": "00",
    "sys/class/bluetooth/hci0/rfkill1/soft": "1\n", "sys/class/bluetooth/hci0/rfkill1/hard": "0\n",
    "proc/modules": "btusb 1 0\nnvidia 1 0\nbtrtl 1 0\n", "proc/uptime": "7200.5 1",
    "proc/sys/kernel/osrelease": "6.8.0-1\n", "etc/os-release": 'NAME=x\nPRETTY_NAME="Ubuntu 24.04 LTS"\n',
    "lib/firmware/intel/ibt-0040-0041.sfi.zst": "",
  }, {
    "sys/bus/usb/devices/1-3/1-3:1.0/driver": "/sys/bus/usb/drivers/btusb",
    "sys/class/bluetooth/hci0/device": "../../../devices/pci0/usb1/1-10/1-10:1.0",
  });
  const used = [];
  const result = await readBluetooth({ root, run: commands({
    "journalctl -k": [
      entry("Linux version SECRET"), entry("audit: user SECRET"), entry("usb 1-3: SerialNumber: SECRET"),
      entry("usb 1-3: new full-speed USB device number 5"), entry("usb 1-4: Product: SECRET phone"),
      entry("bluetooth hci1: Direct firmware load for rtl_bt/rtl8761bu_fw.bin failed with error -2"),
      entry("Bluetooth: hci0: Found device firmware: intel/ibt-0040-0041.sfi"),
      entry("input: Karst's phone AA:BB:CC:DD:EE:FF as /devices/virtual"),
      entry("Bluetooth: hci0: link AA:BB:CC:DD:EE:FF error", 1), entry("Bluetooth: hci0: link AA:BB:CC:DD:EE:01 error", 90),
      entry("usb 2-1: device descriptor read/64, error -71"), "not json",
    ],
    "journalctl -u bluetooth": [entry("Failed to set mode: Blocked through rfkill"), entry("connected to 'SECRET'")],
    "is-active": ["active"], "is-enabled": ["enabled"], "bluetoothctl --version": ["bluetoothctl: 5.72"],
    "hci0 org.bluez.Adapter1 Powered": ["b false"], "hci0 org.bluez.Adapter1 Address": ['s "00:00:00:00:00:00"'],
  }, used) });
  const text = JSON.stringify(result);
  expect(text).not.toContain("SECRET");
  expect(text).not.toContain("AA:BB");
  expect(result.usb).toEqual([
    { port: "1-10", id: "8087:0033", maker: "", product: "", driver: "none" },
    { port: "1-3", id: "2357:0604", maker: "", product: "TP-Link Bluetooth USB Adapter", driver: "btusb" },
  ]);
  expect(result.adapters[0]).toMatchObject({
    name: "hci0", port: "1-10", blocked_by_software: true, blocked_by_switch: false,
    powered: "off", has_address: "no", seen_by_bluetooth_service: true,
  });
  expect(result.firmware).toEqual([
    { name: "rtl_bt/rtl8761bu_fw.bin", present: false }, { name: "intel/ibt-0040-0041.sfi", present: true },
  ]);
  expect(result.system).toMatchObject({ name: "Ubuntu 24.04 LTS", kernel: "6.8.0-1", up_hours: 2 });
  expect(result.service).toEqual({ state: "active", starts_at_boot: "enabled", version: "5.72" });
  expect(result.modules).toEqual(["btrtl", "btusb"]);
  expect(result.log.map((line) => line.text)).toContain("usb 2-1: device descriptor read/64, error -71");
  expect(result.log.find((line) => line.text.includes("link"))).toMatchObject({ times: 2 });
  expect(result.log).toHaveLength(5);
  expect(result.service_log).toHaveLength(1);
  expect(used.some((line) => line.startsWith("dmesg"))).toBe(false);
});

test("without access to the journal it tries dmesg, and says so if that fails too", async () => {
  const root = machine({ "proc/stat": "cpu 1\nbtime 1798440000\n" });
  let result = await readBluetooth({ root, run: commands({ dmesg: ["[   12.5] Bluetooth: Core ver 2.22"] }) });
  expect(result.log_readable).toBe(true);
  expect(result.log[0]).toMatchObject({ text: "Bluetooth: Core ver 2.22", times: 1 });
  result = await readBluetooth({ root, run: commands({}) });
  expect(result).toMatchObject({ log_readable: false, log: [], usb: [], adapters: [] });
  expect(result.service.state).toBe("unknown");
});

test("a long log stays short and keeps the errors", async () => {
  const lines = Array.from({ length: 200 }, (_, n) => entry(`Bluetooth: hci0: step x${n}x`));
  lines.splice(5, 0, entry("Bluetooth: hci0: setting interface failed (110)"));
  const { log } = await readBluetooth({ root: machine({}), run: commands({ "journalctl -k": lines }) });
  expect(log).toHaveLength(40);
  expect(log[0].text).toContain("failed (110)");
});

test("the real commands don't break on a machine without Bluetooth", async () => {
  const result = await readBluetooth();
  expect(result.system.kernel).not.toBe("");
  expect(Array.isArray(result.log)).toBe(true);
}, 40_000);
