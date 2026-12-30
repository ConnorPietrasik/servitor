// Screenshot harness for the Servitor UI demo.
//
// Starts the demo mock server, launches headless Chromium over CDP, and
// captures the desktop console at 1920×1080 (sessions, chat, files, browser,
// dialog, kept, learnings, modals) plus the phone UI at 390×844 for comparison.
// Files land in ui/demo/screenshots/ by default.
//
// Usage: node ui/demo/screenshot.mjs [--out DIR]

import { spawn } from "node:child_process";
import { mkdirSync, writeFileSync, mkdtempSync, rmSync, existsSync } from "node:fs";
import { createServer as createNetServer } from "node:net";
import { tmpdir } from "node:os";
import { join, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { startDemoServer } from "./mock-server.mjs";

const HERE = fileURLToPath(new URL(".", import.meta.url));
const DIST_INDEX = join(HERE, "../dist/index.html");
const DIST_DESKTOP = join(HERE, "../dist/desktop.html");

export const SHOT_NAMES = [
  "desktop-sessions", "desktop-chat", "desktop-chat-top",
  "desktop-chat-expanded", "desktop-files", "desktop-browser",
  "desktop-dialog", "desktop-dialog-browser", "desktop-kept",
  "desktop-learnings", "desktop-new-session", "desktop-model-picker",
  "desktop-capabilities", "mobile-sessions", "mobile-chat",
];

export function parseArgs() {
  const args = process.argv.slice(2);
  let out = join(HERE, "screenshots");
  let only = null;
  for (let i = 0; i < args.length; i++) {
    const a = args[i];
    if (a === "--out") {
      if (!args[i + 1]) throw new Error("--out needs a directory");
      out = resolve(args[i + 1]);
      i++;
    } else if (a === "--only") {
      if (!args[i + 1]) throw new Error("--only needs a job name");
      only = args[i + 1];
      if (!SHOT_NAMES.includes(only)) {
        throw new Error(`unknown screenshot job: ${only}`);
      }
      i++;
    } else {
      throw new Error(`unknown argument: ${a}`);
    }
  }
  return { out, only };
}

function freePort() {
  return new Promise((resolvePort, reject) => {
    const s = createNetServer();
    s.on("error", reject);
    s.listen(0, "127.0.0.1", () => {
      const addr = s.address();
      const port = typeof addr === "object" && addr ? addr.port : 0;
      s.close(() => resolvePort(port));
    });
  });
}

function sleep(ms) {
  return new Promise((r) => setTimeout(r, ms));
}

async function waitJson(url, timeoutMs = 15000) {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    try {
      const r = await fetch(url);
      if (r.ok) return await r.json();
    } catch {
      /* not up yet */
    }
    await sleep(100);
  }
  throw new Error(`timed out waiting for ${url}`);
}

class Cdp {
  constructor(wsUrl) {
    this.ws = new WebSocket(wsUrl);
    this.nextId = 1;
    this.pending = new Map();
    this.closed = false;
  }
  async open() {
    await new Promise((resolveOpen, reject) => {
      const onOpen = () => {
        this.ws.removeEventListener("open", onOpen);
        this.ws.removeEventListener("error", onErr);
        resolveOpen();
      };
      const onErr = (e) => {
        this.ws.removeEventListener("open", onOpen);
        this.ws.removeEventListener("error", onErr);
        reject(new Error(`CDP websocket error: ${e?.message ?? e}`));
      };
      this.ws.addEventListener("open", onOpen);
      this.ws.addEventListener("error", onErr);
    });
    this.ws.addEventListener("message", (ev) => {
      const raw = typeof ev.data === "string" ? ev.data : Buffer.from(ev.data).toString();
      let msg;
      try {
        msg = JSON.parse(raw);
      } catch {
        return;
      }
      if (typeof msg.id === "number") {
        const p = this.pending.get(msg.id);
        if (!p) return;
        this.pending.delete(msg.id);
        if (msg.error) p.reject(new Error(msg.error.message ?? JSON.stringify(msg.error)));
        else p.resolve(msg.result ?? {});
      }
    });
    this.ws.addEventListener("close", () => {
      this.closed = true;
      for (const p of this.pending.values()) p.reject(new Error("CDP socket closed"));
      this.pending.clear();
    });
  }
  send(method, params = {}) {
    if (this.closed) throw new Error("CDP socket closed");
    const id = this.nextId++;
    return new Promise((resolveCmd, reject) => {
      this.pending.set(id, { resolve: resolveCmd, reject });
      this.ws.send(JSON.stringify({ id, method, params }));
    });
  }
  async eval(expression) {
    const r = await this.send("Runtime.evaluate", {
      expression,
      returnByValue: true,
      awaitPromise: true,
    });
    if (r.exceptionDetails) {
      throw new Error(
        `eval failed: ${r.exceptionDetails.text ?? r.exceptionDetails.exception?.description ?? "?"}`,
      );
    }
    return r.result?.value;
  }
  async navigate(url, width, height) {
    await this.send("Emulation.setDeviceMetricsOverride", {
      width,
      height,
      deviceScaleFactor: 1,
      mobile: false,
    });
    await this.send("Page.navigate", { url });
    const deadline = Date.now() + 10000;
    while (Date.now() < deadline) {
      try {
        const state = await this.eval("document.readyState");
        if (state === "complete") break;
      } catch {
        /* navigation in progress */
      }
      await sleep(100);
    }
    await sleep(900);
  }
  async click(selectorOrJs) {
    const ok = await this.eval(selectorOrJs);
    await sleep(700);
    if (!ok) throw new Error(`click target missing: ${selectorOrJs}`);
    return ok;
  }
  async clickButton(text) {
    return this.click(
      `(() => { const els = [...document.querySelectorAll('button')]; const el = els.find(b => b.textContent.trim() === ${JSON.stringify(text)}); if (!el) return false; el.click(); return true; })()`,
    );
  }
  async shot(path) {
    const r = await this.send("Page.captureScreenshot", {
      format: "png",
      fromSurface: true,
      captureBeyondViewport: false,
    });
    writeFileSync(path, Buffer.from(r.data, "base64"));
  }
}

async function main() {
  const { out, only } = parseArgs();
  let failures = 0;
  let ran = 0;
  mkdirSync(out, { recursive: true });
  if (!existsSync(DIST_INDEX) || !existsSync(DIST_DESKTOP)) {
    console.error("ui/dist is not built — run `npm run build` in ui/ first.");
    process.exit(1);
  }
  const debugPort = await freePort();
  const profileDir = mkdtempSync(join(tmpdir(), "servitor-shots-"));
  const chromiumBin = process.env.CHROMIUM ?? "chromium";
  const chromium = spawn(
    chromiumBin,
    [
      "--headless=new",
      "--no-sandbox",
      "--disable-gpu",
      "--hide-scrollbars",
      "--no-first-run",
      "--no-default-browser-check",
      "--disable-dev-shm-usage",
      "--force-device-scale-factor=1",
      "--remote-debugging-port=" + String(debugPort),
      "--user-data-dir=" + profileDir,
      "about:blank",
    ],
    { stdio: ["ignore", "ignore", "pipe"] },
  );
  let stderr = "";
  chromium.stderr?.on("data", (d) => {
    stderr += d.toString();
  });
  let cdp = null;
  let targets = null;
  try {
    targets = await waitJson(`http://127.0.0.1:${debugPort}/json/list`);
    const page = targets.find((t) => t.type === "page");
    if (!page?.webSocketDebuggerUrl) throw new Error("no page target in Chromium");
    cdp = new Cdp(page.webSocketDebuggerUrl);
    await cdp.open();
    await cdp.send("Page.enable");
    await cdp.send("Runtime.enable");

    let base = "";
    const shotDesktop = (route, idx) => `${base}/desktop?shot=${idx}#${route}`;
    const shotMobile = (route, idx) => `${base}/?shot=${idx}#${route}`;
    let shotIdx = 0;
    const desktop = { width: 1920, height: 1080 };
    const mobile = { width: 390, height: 844 };

    const jobs = [
      {
        name: "desktop-sessions",
        run: async () => {
          await cdp.navigate(shotDesktop("/", shotIdx), desktop.width, desktop.height);
          await cdp.shot(join(out, "desktop-sessions.png"));
        },
      },
      {
        name: "desktop-chat",
        run: async () => {
          await cdp.navigate(shotDesktop("/s/s-demo", shotIdx), desktop.width, desktop.height);
          await cdp.shot(join(out, "desktop-chat.png"));
        },
      },
      {
        name: "desktop-chat-top",
        run: async () => {
          await cdp.navigate(shotDesktop("/s/s-demo", shotIdx), desktop.width, desktop.height);
          const scrolled = await cdp.eval("(() => { const el = document.querySelector('.messages'); if (!el) return false; el.scrollTop = 0; return true; })()");
          if (!scrolled) throw new Error("messages list missing");
          await sleep(500);
          await cdp.shot(join(out, "desktop-chat-top.png"));
        },
      },
      {
        name: "desktop-chat-expanded",
        run: async () => {
          await cdp.navigate(shotDesktop("/s/s-demo", shotIdx), desktop.width, desktop.height);
          await cdp.click(
            `(() => { const labels = [...document.querySelectorAll('.settings-row label')]; let n = 0; for (const l of labels) { const t = l.textContent.trim().toLowerCase(); if (t.startsWith('thinking') || t.startsWith('tools')) { const inp = l.querySelector('input[type=checkbox]'); if (inp) { inp.click(); n++; } } } return n === 2; })()`,
          );
          await sleep(900);
          await cdp.shot(join(out, "desktop-chat-expanded.png"));
        },
      },
      {
        name: "desktop-files",
        run: async () => {
          await cdp.navigate(shotDesktop("/s/s-demo", shotIdx), desktop.width, desktop.height);
          await cdp.clickButton("Files");
          await cdp.shot(join(out, "desktop-files.png"));
        },
      },
      {
        name: "desktop-browser",
        run: async () => {
          await cdp.navigate(shotDesktop("/s/s-demo", shotIdx), desktop.width, desktop.height);
          await cdp.clickButton("Browser");
          await cdp.shot(join(out, "desktop-browser.png"));
        },
      },
      {
        name: "desktop-dialog",
        run: async () => {
          await cdp.navigate(shotDesktop("/s/s-dialog", shotIdx), desktop.width, desktop.height);
          await cdp.shot(join(out, "desktop-dialog.png"));
        },
      },
      {
        name: "desktop-dialog-browser",
        run: async () => {
          await cdp.navigate(shotDesktop("/s/s-dialog", shotIdx), desktop.width, desktop.height);
          await cdp.clickButton("Browser");
          await cdp.shot(join(out, "desktop-dialog-browser.png"));
        },
      },
      {
        name: "desktop-kept",
        run: async () => {
          await cdp.navigate(shotDesktop("/kept", shotIdx), desktop.width, desktop.height);
          await cdp.shot(join(out, "desktop-kept.png"));
        },
      },
      {
        name: "desktop-learnings",
        run: async () => {
          await cdp.navigate(shotDesktop("/learnings", shotIdx), desktop.width, desktop.height);
          await cdp.shot(join(out, "desktop-learnings.png"));
        },
      },
      {
        name: "desktop-new-session",
        run: async () => {
          await cdp.navigate(shotDesktop("/", shotIdx), desktop.width, desktop.height);
          await cdp.click(
            `(() => { const b = document.querySelector('.d-head-actions .btn.primary'); if (!b) return false; b.click(); return true; })()`,
          );
          await sleep(500);
          await cdp.shot(join(out, "desktop-new-session.png"));
        },
      },
      {
        name: "desktop-model-picker",
        run: async () => {
          await cdp.navigate(shotDesktop("/s/s-demo", shotIdx), desktop.width, desktop.height);
          await cdp.click(
            `(() => { const b = document.querySelector('.d-chat .chip.model'); if (!b || b.tagName !== 'BUTTON') return false; b.click(); return true; })()`,
          );
          await cdp.shot(join(out, "desktop-model-picker.png"));
        },
      },
      {
        name: "desktop-capabilities",
        run: async () => {
          await cdp.navigate(shotDesktop("/s/s-demo", shotIdx), desktop.width, desktop.height);
          await cdp.click(
            `(() => { const b = document.querySelector('.d-chat .chip.stable'); if (!b) return false; b.click(); return true; })()`,
          );
          await sleep(500);
          await cdp.shot(join(out, "desktop-capabilities.png"));
        },
      },
      {
        name: "mobile-sessions",
        run: async () => {
          await cdp.navigate(shotMobile("/", shotIdx), mobile.width, mobile.height);
          await cdp.shot(join(out, "mobile-sessions.png"));
        },
      },
      {
        name: "mobile-chat",
        run: async () => {
          await cdp.navigate(shotMobile("/s/s-demo", shotIdx), mobile.width, mobile.height);
          await cdp.shot(join(out, "mobile-chat.png"));
        },
      },
    ];

    for (let idx = 0; idx < jobs.length; idx++) {
      const j = jobs[idx];
      shotIdx = idx;
      if (only && j.name !== only) continue;
      ran += 1;
      let shotDemo = null;
      try {
        // each shot gets its own mock server (fresh fixtures and a fresh
        // origin), so settings toggles, scroll pins and staged records
        // written by an earlier shot cannot carry over
        shotDemo = await startDemoServer({ port: 0 });
        base = shotDemo.url;
        await j.run();
        console.log(`shot ${j.name}`);
      } catch (e) {
        failures += 1;
        console.error(`FAILED ${j.name}: ${e.message}`);
      } finally {
        if (shotDemo) await shotDemo.close();
      }
    }
  } finally {
    if (cdp) {
      try {
        await cdp.send("Browser.close");
      } catch {
        /* socket gone */
      }
    }
    chromium.kill();
    try {
      rmSync(profileDir, { recursive: true, force: true });
    } catch {
      /* leftover temp dir is harmless */
    }
    if (stderr && !cdp) console.error(stderr.slice(0, 1000));
  }
  if (only && ran === 0) {
    console.error(`no screenshot job matches --only ${only}`);
    process.exitCode = 1;
    return;
  }
  if (failures > 0) {
    console.error(`${failures} screenshot job(s) failed`);
    process.exitCode = 1;
    return;
  }
  console.log(`screenshots written to ${out}`);
}

const isMain =
  Boolean(process.argv[1]) &&
  resolve(process.argv[1]) === fileURLToPath(new URL(import.meta.url));
if (isMain) await main();
