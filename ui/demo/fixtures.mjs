// Demo fixtures for the Servitor UI screenshot harness.
//
// The mock server serves these shapes through the same /api/v1 endpoints the
// app serves, so both the phone UI and the desktop UI render against realistic
// data without a guest, a VM, or a live pi process. Capabilities and models are
// read from agent-config so the demo cannot drift from what the repo declares.

import { createHash } from "node:crypto";
import { readdirSync, readFileSync, statSync } from "node:fs";
import { fileURLToPath } from "node:url";

const REPO = fileURLToPath(new URL("../..", import.meta.url));
const CONFIG_DIR = `${REPO}/agent-config`;

// Guest layout and port bases come from the repo's own records rather than
// hardcoded copies, so a deployment default moving cannot leave the demo
// describing a world the app does not run.
function readRepo(path) {
  return readFileSync(`${REPO}/${path}`, "utf8");
}
function envExampleValue(name) {
  const line = readRepo(".env.example")
    .split("\n")
    .find((l) => l.startsWith(`${name}=`));
  if (!line) throw new Error(`.env.example has no ${name}=`);
  const value = line.slice(name.length + 1).trim();
  if (!value) throw new Error(`.env.example ${name} is empty`);
  return value;
}
function envExampleInt(name) {
  const v = Number(envExampleValue(name));
  if (!Number.isInteger(v)) throw new Error(`.env.example ${name} is not an integer`);
  return v;
}
function guestStateRoot() {
  const unit = readRepo("deploy/guest/servitor.service");
  const m = /--state\s+(\S+)/.exec(unit);
  if (!m || !m[1].startsWith("/")) throw new Error("servitor.service carries no --state path");
  return m[1];
}
function guestNodeBin() {
  const build = readRepo("deploy/guest/build.sh");
  const m = /NODE_BIN="(\/[^"]+)"/.exec(build);
  if (!m) throw new Error("deploy/guest/build.sh carries no node path fallback");
  return m[1];
}
export const BROWSER_CDP_BASE = envExampleInt("SERVITOR_BROWSER_CDP_PORT_BASE");
export const BROWSER_VNC_BASE = envExampleInt("SERVITOR_BROWSER_VNC_PORT_BASE");
export const GUEST_STATE_ROOT = guestStateRoot();
export const GUEST_NODE_BIN = guestNodeBin();

function readJson(name) {
  return JSON.parse(readFileSync(`${CONFIG_DIR}/${name}`, "utf8"));
}

function sha256Hex(value) {
  const buf = typeof value === "string" ? Buffer.from(value, "utf8") : value;
  return createHash("sha256").update(buf).digest("hex");
}

function sortedValue(value) {
  if (Array.isArray(value)) return value.map(sortedValue);
  if (value && typeof value === "object") {
    const out = {};
    for (const key of Object.keys(value).sort()) out[key] = sortedValue(value[key]);
    return out;
  }
  return value;
}

function canonicalJson(value) {
  return JSON.stringify(sortedValue(value));
}

function digest12Canonical(value) {
  return sha256Hex(canonicalJson(value)).slice(0, 12);
}

function digest12Parts(...parts) {
  return sha256Hex(parts.join("\0")).slice(0, 12);
}

function dirFootprint(dir) {
  let files = 0;
  let bytes = 0;
  function walk(path) {
    for (const entry of readdirSync(path, { withFileTypes: true })) {
      const full = `${path}/${entry.name}`;
      if (entry.isDirectory()) {
        walk(full);
      } else if (entry.isFile()) {
        files += 1;
        bytes += statSync(full).size;
      }
    }
  }
  walk(dir);
  return { bytes, files };
}

const CONFIG_FOOTPRINT = dirFootprint(CONFIG_DIR);
export const CONFIG_VERSION = "v2";
export const OLD_CONFIG_VERSION = "v1";
const CAPS_TEXT = readFileSync(`${CONFIG_DIR}/capabilities.json`, "utf8");
const CATALOGUE_SHA = digest12Parts(CONFIG_VERSION, CAPS_TEXT);
const OLD_CATALOGUE_SHA = digest12Parts(OLD_CONFIG_VERSION, CAPS_TEXT);
export const BOARD_NOTES = readFileSync(
  `${CONFIG_DIR}/skills/job-apply/references/ats.md`, "utf8",
);

// durable areas the status payload does not size: golden seed bytes and one
// config version's own files, both counted by the browser/config area meters
export const GOLDEN_BYTES = 12_000_000;
export const GOLDEN_FILES = 6;
export const CONFIG_BYTES = CONFIG_FOOTPRINT.bytes;
export const CONFIG_FILES = CONFIG_FOOTPRINT.files;

const GRANTABLE_ENV_ORDER = [
  "EXA_API_KEY",
  "PI_WEB_ACCESS_CACHE_ROOT",
  "SERVITOR_GEN_BASE_URL",
  "SERVITOR_BROWSER_CDP_URL",
];
const DEMO_EXTENSION_PATHS = {
  "web-access": "/opt/pi-ext/pi-web-access",
  "write-prose": "/opt/pi-ext/pi-write-prose",
};
const LAUNCH_FLAGS = [
  "--mode", "rpc",
  "--no-approve", "--no-context-files", "--no-extensions",
  "--no-skills", "--no-prompt-templates",
];
const READ_ONLY_TOOLS = ["find", "grep", "ls", "read"];

/** The ledger's whitespace/lowercase normalization (app/learn.py norm). */
export function normText(s) {
  return String(s ?? "").toLowerCase().split(/\s+/).filter(Boolean).join(" ");
}

/** The fact id: hash of the normalized command and failure (app/learn.py). */
export function entryId(verified, because) {
  return createHash("sha256")
    .update(`${normText(verified)}|${normText(because)}`)
    .digest("hex")
    .slice(0, 12);
}

/** Normalize a host key the way app/learn.py clean_host does. */
export function cleanHost(raw) {
  let s = String(raw ?? "").trim().toLowerCase();
  const scheme = s.indexOf("://");
  if (scheme >= 0) s = s.slice(scheme + 3);
  s = s.split("/")[0].split("?")[0];
  const at = s.lastIndexOf("@");
  if (at >= 0) s = s.slice(at + 1);
  s = s.split(":")[0];
  return s.replace(/[^a-z0-9.\-]/g, "").replace(/^\.+/, "").slice(0, 120);
}

function pyJsonString(value) {
  const quoted = JSON.stringify(String(value));
  return quoted.replace(/[\u007f-\uffff]/g, (ch) =>
    `\\u${ch.charCodeAt(0).toString(16).padStart(4, "0")}`);
}

/** Render one host's ledger bytes as app/learn.py render_ledger does: keys
  sorted, Python json.dumps default separators and ensure_ascii escapes. */
export function renderLedgerBytes(entries) {
  const rows = new Map();
  for (const e of entries ?? []) {
    if (e?.id) rows.set(e.id, e);
  }
  const keys = ["board", "because", "host", "id", "job", "seen", "title", "url", "verified"];
  const lines = [];
  for (const id of [...rows.keys()].sort()) {
    const e = rows.get(id);
    const obj = {};
    for (const k of keys) obj[k] = k === "id" ? id : (e[k] ?? "");
    lines.push("{" + keys.map((k) =>
      `${pyJsonString(k)}: ${pyJsonString(obj[k])}`).join(", ") + "}\n");
  }
  return Buffer.from(lines.join(""), "utf8");
}

/** The catalogue closure rule (app/caps.py Catalogue.closure): verify the
  set is complete, then return its atoms in catalogue order. */
export function orderedClosure(caps, ids) {
  const wanted = new Set(ids);
  for (const id of [...wanted].sort()) {
    const atom = caps.atoms.get(id);
    if (!atom) throw new Error(`capability '${id}' is not in this config version's catalogue`);
    for (const dep of atom.requires ?? []) {
      if (!wanted.has(dep)) {
        throw new Error(`capability '${id}' requires '${dep}': add it to the set`);
      }
    }
  }
  return [...caps.atoms.keys()].filter((id) => wanted.has(id));
}

/** The session capabilities payload: the same shape and launch line the app
  explains for a session's grant. */
export function sessionCapabilitiesPayload({
  sid, grant, atoms, caps, defaultTools, configVersion, sessionFile, live,
  respawned = false,
}) {
  const unique = (xs) => [...new Set(xs)];
  const rawExtNames = unique(atoms.flatMap((a) =>
    (a.extensions ?? []).filter((e) => !String(e).startsWith("builtin:")),
  ));
  const builtins = unique(atoms.flatMap((a) =>
    (a.extensions ?? []).filter((e) => String(e).startsWith("builtin:")),
  )).sort();
  const skills = unique(atoms.flatMap((a) => a.skills ?? []));
  const hasRawExtension = (a) =>
    (a.extensions ?? []).some((e) => !String(e).startsWith("builtin:"));
  const inherit = grant?.tools === "*";
  const atomTools = unique(atoms.flatMap((a) => a.tools ?? []));
  const extTools = unique(
    atoms.filter(hasRawExtension).flatMap((a) => a.tools ?? []),
  );
  const tools = inherit
    ? {
      mode: "inherit",
      declared: unique([...(defaultTools ?? []), ...extTools]).sort(),
      granted_but_not_declared: unique(
        atoms.filter((a) => !hasRawExtension(a)).flatMap((a) => a.tools ?? []),
      )
        .filter((t) => !(defaultTools ?? []).includes(t))
        .sort(),
    }
    : {
      mode: "allowlist",
      declared: atomTools.sort(),
      granted_but_not_declared: [],
    };
  const prompt = grant?.prompt ?? null;
  const mcp = atoms.some((a) =>
    (a.extensions ?? []).includes("builtin:mcp"),
  );
  const browser = atoms.some((a) => !!a.browser);
  const lib = atoms.some((a) => !!a.lib);
  const env = GRANTABLE_ENV_ORDER.filter((k) =>
    atoms.some((a) => (a.env ?? []).includes(k)),
  );
  const lower = `${GUEST_STATE_ROOT}/config/${configVersion ?? CONFIG_VERSION}`;
  const extPaths = rawExtNames.map((n) => DEMO_EXTENSION_PATHS[n] ?? `/opt/pi-ext/${n}`);
  const extNames = extPaths.map((p) => p.split("/").filter(Boolean).pop() ?? p);
  const argv = live
    ? [
      GUEST_NODE_BIN,
      "/usr/lib/node_modules/@earendil-works/pi-coding-agent/dist/cli.js",
      ...LAUNCH_FLAGS,
      "--session-dir", `${GUEST_STATE_ROOT}/sessions/${sid}`,
      ...(respawned
        ? ["--session", sessionFile ?? `${GUEST_STATE_ROOT}/sessions/${sid}/${sid}.jsonl`]
        : ["--session-id", sid]),
      ...(inherit ? [] : ["--tools", tools.declared.join(",")]),
      ...(mcp ? [] : ["--exclude-tools", "mcp__*", "--no-mcp"]),
      ...(prompt ? ["--system-prompt", `${lower}/${prompt}`] : []),
      ...extPaths.flatMap((p) => ["-e", p]),
      ...builtins.flatMap((n) => ["-e", n]),
      ...skills.flatMap((k) => ["--skill", `${lower}/skills/${k}`]),
    ]
    : null;
  const grantBody = {
    capabilities: grant?.capabilities ?? [],
    tools: grant?.tools ?? null,
    prompt: grant?.prompt ?? null,
    browser: !!grant?.browser,
    lib: !!grant?.lib,
    preset: grant?.preset ?? null,
    catalogue_sha: grant?.catalogue_sha ?? "",
  };
  return {
    session_id: sid,
    preset: grant?.preset ?? null,
    sha: digest12Canonical(grantBody),
    catalogue_sha: grant?.catalogue_sha ?? caps.catalogue_sha,
    capabilities: atoms.map((a) => ({
      id: a.id,
      title: a.title,
      group: caps.groups.find((gr) => gr.capabilities.some((x) => x.id === a.id))?.id ?? "",
      doc: a.doc,
    })),
    tools,
    extensions: [...extNames, ...builtins],
    skills,
    prompt,
    env,
    browser,
    lib,
    mcp,
    missing_extensions: [],
    argv,
  };
}

function promptNames() {
  return readdirSync(CONFIG_DIR)
    .filter((n) => /^[A-Z][A-Z0-9_]*\.md$/.test(n) && n !== "SYSTEM.md")
    .sort();
}

function presetSha(preset) {
  return digest12Canonical({
    capabilities: preset.capabilities,
    doc: preset.doc,
    id: preset.id,
    prompt: preset.prompt,
    title: preset.title,
    tools: preset.tools,
  });
}

function buildCapabilities() {
  const raw = readJson("capabilities.json");
  const atoms = new Map();
  const groups = [];
  const byGroup = new Map();
  for (const a of raw.capabilities ?? []) {
    const atom = {
      id: a.id,
      title: a.title,
      doc: a.doc ?? "",
      tools: a.tools ?? [],
      requires: a.requires ?? [],
      skills: a.skills ?? [],
      // the picker payload's extension list carries both extensions and
      // builtins (app/caps.py picker_payload)
      extensions: [...(a.extensions ?? []), ...(a.builtins ?? [])],
      env: a.env ?? [],
      browser: !!a.browser,
      lib: !!a.mount_lib,
    };
    atoms.set(atom.id, atom);
    if (!byGroup.has(a.group)) {
      const g = { id: a.group, capabilities: [] };
      byGroup.set(a.group, g);
      groups.push(g);
    }
    byGroup.get(a.group).capabilities.push(atom);
  }
  const presets = [];
  for (const p of raw.presets ?? []) {
    const preset = {
      id: p.id,
      title: p.title,
      doc: p.doc ?? "",
      tools: p.tools === "*" ? "*" : null,
      capabilities: p.capabilities ?? [],
      prompt: p.prompt ?? null,
      origin: "repo",
    };
    preset.sha = presetSha(preset);
    presets.push(preset);
  }
  // a human-saved set, so the manage pane and saved-set badges have something
  // of their own to show
  const research = {
    id: "research",
    title: "Research desk",
    doc: "research desk: read, search and web reach; no shell, no writes",
    tools: null,
    capabilities: ["read", "grep", "find", "ls", "web", "search", "lib"],
    prompt: null,
    origin: "human",
  };
  research.sha = presetSha(research);
  presets.push(research);
  // narrowest shipped read-only preset, ranked by closure size (app/caps.py)
  const readOnly = new Set(READ_ONLY_TOOLS);
  let defaultPreset = null;
  let bestN = -1;
  for (const p of presets) {
    if (p.origin !== "repo") continue;
    const seen = new Set();
    const add = (id) => {
      if (seen.has(id)) return;
      const atom = atoms.get(id);
      if (!atom) return;
      seen.add(id);
      for (const dep of atom.requires ?? []) add(dep);
    };
    for (const id of p.capabilities ?? []) add(id);
    const tools = new Set([...seen].flatMap((id) => atoms.get(id)?.tools ?? []));
    if (tools.size === 0 || [...tools].some((t) => !readOnly.has(t))) continue;
    if (defaultPreset === null || seen.size < bestN) {
      defaultPreset = p.id;
      bestN = seen.size;
    }
  }
  return {
    config_version: CONFIG_VERSION,
    catalogue_sha: CATALOGUE_SHA,
    default_preset: defaultPreset,
    prompts: promptNames(),
    read_only_tools: [...READ_ONLY_TOOLS],
    groups,
    presets,
    atoms,
  };
}

function buildCatalog() {
  const raw = readJson("models.json");
  const settings = readJson("settings.json");
  const models = [];
  for (const [provider, p] of Object.entries(raw.providers ?? {})) {
    for (const m of p.models ?? []) {
      models.push({
        provider,
        id: m.id,
        name: m.name ?? m.id,
        input: m.input ?? ["text"],
        contextWindow: m.contextWindow ?? null,
        maxTokens: m.maxTokens ?? null,
      });
    }
  }
  const dp = settings.defaultProvider ?? models[0]?.provider ?? null;
  const dm = settings.defaultModel ?? models[0]?.id ?? null;
  const def = models.find((m) => m.provider === dp && m.id === dm) ?? models[0] ?? null;
  return { version: CONFIG_VERSION, default: def, models };
}

function buildOldCatalog(current) {
  // an older config version has the same default model but lacks the newer
  // tp2 Muse-Glimmer model added to the active catalog
  const models = current.models.filter((m) => m.id !== "Muse-Glimmer-1.5-30B");
  const def = (current.default
    && models.find((m) => m.provider === current.default.provider && m.id === current.default.id))
    ?? models[0] ?? null;
  return { version: OLD_CONFIG_VERSION, default: def, models };
}

function grantFor(caps, presetId, configVersion = CONFIG_VERSION) {
  const preset = caps.presets.find((p) => p.id === presetId);
  if (!preset) return null;
  const ids = orderedClosure(caps, preset.capabilities);
  const atoms = ids.map((id) => caps.atoms.get(id)).filter(Boolean);
  const browser = atoms.some((a) => a.browser);
  const lib = atoms.some((a) => a.lib);
  return {
    capabilities: ids,
    tools: preset.tools,
    prompt: preset.prompt ?? null,
    browser,
    lib,
    preset: preset.id,
    catalogue_sha: configVersion === OLD_CONFIG_VERSION ? OLD_CATALOGUE_SHA : CATALOGUE_SHA,
  };
}

function buildMessages() {
  const now = Math.floor(Date.now() / 1000);
  const ts = (offsetSec) => new Date((now + offsetSec) * 1000).toISOString();

  function user(id, text, offset) {
    return {
      id,
      parent_id: null,
      timestamp: ts(offset),
      role: "user",
      text,
      thinking: "",
      thinking_signature: "",
      tool_calls: [],
    };
  }
  function assistant(id, {
    thinking = "", text = "", tools = [], model, usage, offset,
    signature = "",
  }) {
    const blocks = [];
    if (thinking) blocks.push({ kind: "thinking", chars: thinking.length });
    if (text) blocks.push({ kind: "text", chars: text.length });
    for (const _tc of tools) blocks.push({ kind: "tool" });
    return {
      id,
      parent_id: null,
      timestamp: ts(offset),
      role: "assistant",
      text,
      thinking,
      thinking_signature: signature,
      tool_calls: tools.map((t) => ({
        id: t.id,
        name: t.name,
        arguments: t.arguments ?? {},
      })),
      blocks: blocks.length ? blocks : undefined,
      ...(model ? { model } : {}),
      ...(usage ? { usage } : {}),
    };
  }
  function toolResult(id, callId, name, result, offset, extra = {}) {
    return {
      id,
      parent_id: null,
      timestamp: ts(offset),
      role: "tool_result",
      text: result,
      thinking: "",
      thinking_signature: "",
      tool_calls: [],
      tool_call_id: callId,
      tool_name: name,
      is_error: false,
      result,
      ...extra,
    };
  }
  function compaction(id, summary, tokensBefore, offset) {
    return {
      id,
      parent_id: null,
      timestamp: ts(offset),
      role: "compaction",
      text: "",
      thinking: "",
      thinking_signature: "",
      tool_calls: [],
      summary,
      tokens_before: tokensBefore,
    };
  }

  const routeYaml = [
    "http:",
    "  routers:",
    "    servitor:",
    "      rule: \"Host(`servitor.pietrasik.top`)\"",
    "      entryPoints:",
    "        - websecure",
    "      middlewares:",
    "        - auth-chain@file",
    "        - servitor-edge@file",
    "      service: servitor",
    "  services:",
    "    servitor:",
    "      loadBalancer:",
    "        servers:",
    "          - url: \"http://VM_INGRESS_IP:SERVITOR_PORT\"",
    "        passHostHeader: true",
    "        responseForwarding:",
    "          flushInterval: 100ms",
  ].join("\n");

  const syncExcerpt = [
    "UI_SRC_SHA=\"$(cd \"$REPO/ui\" && find . -type f -not -path './node_modules/*' -not -path './dist/*' -not -path './demo/*' -not -path './test/*' -not -path './.ui-src-sha' | LC_ALL=C sort | xargs -r sha256sum | sha256sum | cut -d' ' -f1)\"",
    "if [[ ! -f \"$REPO/ui/dist/index.html\" || ! -f \"$REPO/ui/dist/desktop.html\" || \"$(cat \"$REPO/ui/.ui-src-sha\" 2>/dev/null || true)\" != \"$UI_SRC_SHA\" ]]; then",
    "  echo \"sync: building ui (vite)…\"",
    "  ( cd \"$REPO/ui\" && npm ci --no-audit --no-fund >/dev/null && npm run build >/dev/null ) \\",
    "    || { echo \"ui build failed (npm ci + npm run build in $REPO/ui)\" >&2; exit 1; }",
    "  echo \"$UI_SRC_SHA\" > \"$REPO/ui/.ui-src-sha\"",
    "fi",
    "bash \"$REPO/deploy/check_ui_dist.sh\" \"$REPO/ui/dist\"",
  ].join("\n");

  const demo = [
    user(
      "e1",
      "Check the portcullis route and the deploy notes, then tell me what the desktop UI entry needs.",
      -1500,
    ),
    assistant("e2", {
      thinking:
        "I should read the route file and the deploy notes before changing anything. The portcullis route is the edge gate, so I need to confirm its middleware chain and SSE flush setting first.",
      text: "I'll read the route config and the deploy notes first.",
      tools: [
        {
          id: "call_read1",
          name: "read",
          arguments: { path: "deploy/portcullis/traefik-dynamic/servitor.yml" },
        },
      ],
      model: "Default",
      usage: { totalTokens: 1200 },
      signature: "sig-demo",
      offset: -1480,
    }),
    toolResult("e3", "call_read1", "read", routeYaml, -1470, {
      images: [{ mime: "image/png", bytes: 1234, data: "DEMO_BASE64" }],
    }),
    assistant("e4", {
      thinking:
        "The route is sound: it carries the edge credential middleware and sets responseForwarding.flushInterval to 100ms, with no readTimeout. Next I'll check the UI dist certification and how sync builds the bundle.",
      text:
        "The route carries the edge credential middleware and `responseForwarding.flushInterval: 100ms`, with no `readTimeout`. Now I'll check the UI dist certification.",
      tools: [
        {
          id: "call_bash1",
          name: "bash",
          arguments: { command: "bash deploy/check_ui_dist.sh ui/dist" },
        },
        {
          id: "call_read2",
          name: "read",
          arguments: { path: "deploy/sync.sh" },
        },
      ],
      model: "Default",
      usage: { totalTokens: 2100 },
      offset: -1450,
    }),
    toolResult(
      "e5",
      "call_bash1",
      "bash",
      "ui dist certified (7 files, index.html + desktop.html references resolve)",
      -1440,
    ),
    toolResult("e6", "call_read2", "read", syncExcerpt, -1435),
    user("e7", "Good. Will /desktop resolve through the SPA fallback?", -1400),
    assistant("e8", {
      thinking:
        "The spa route serves any dist file that resolves inside ui_root, and a directory falls back to index.html — so /desktop needs an explicit branch.",
      text:
        "Not as it stands: `/desktop` is a path whose candidate is `ui_dist/desktop`, not a file, so it falls back to the phone UI's index.html. I'll add a branch for the desktop page.",
      tools: [
        {
          id: "call_edit1",
          name: "edit",
          arguments: {
            path: "app/api/app.py",
            oldText: '            candidate = (ui_dist / path) if path else ui_dist / "index.html"',
            newText:
              '            # the separate desktop console lives beside the phone UI in the\n'
              + '            # dist: /desktop serves its page (its own hashed assets live under\n'
              + '            # /assets), and desktop.html resolves through the same containment\n'
              + '            # check as every other served file\n'
              + '            if path in ("desktop", "desktop/") and (ui_dist / "desktop.html").is_file():\n'
              + '                desktop_candidate = ui_dist / "desktop.html"\n'
              + '                try:\n'
              + '                    if desktop_candidate.resolve().is_relative_to(ui_root):\n'
              + '                        return FileResponse(str(desktop_candidate))\n'
              + '                except OSError:\n'
              + '                    pass\n'
              + '            candidate = (ui_dist / path) if path else ui_dist / "index.html"',
          },
        },
      ],
      model: "Default",
      usage: { totalTokens: 3200 },
      offset: -1380,
    }),
    toolResult("e9", "call_edit1", "edit", "edited app/api/app.py (+11 -0 lines)", -1360),
    compaction(
      "e10",
      "Earlier turns verified the portcullis route, the UI dist gate, and the deploy sync flow.",
      42000,
      -1340,
    ),
    user("e11", "Now finish the desktop entry and verify it at 1920×1080.", -1300),
    assistant("e12", {
      thinking:
        "The desktop entry needs its own page, hashed assets, and centered dialogs instead of bottom sheets. I'll keep the shared chat engine so every stream and projection rule stays identical, then screenshot the result.",
      text:
        "The desktop entry is now served at `/desktop` from its own `desktop.html` bundle alongside the phone UI.\n\nIt keeps the same session truth and stream discipline as the phone UI — one shared chat engine, a persistent sidebar, a wide transcript column, and centered dialogs instead of bottom sheets.\n\nThe demo harness renders both pages against sample fixtures, so you can screenshot the 1920×1080 layout without a live guest.",
      model: "Default",
      usage: { totalTokens: 48200 },
      offset: -1280,
    }),
  ];

  const dialog = [
    user(
      "d1",
      "Pull the job board postings and check the apply form.",
      -900,
    ),
    assistant("d2", {
      thinking:
        "The browser is up and the board has two listings. The extension is asking which listing to scrape before I can continue.",
      text:
        "I'll open the board and check how its save button behaves — the extension is asking which listing to scrape.",
      model: "Qwen4-35B @ tp2",
      usage: { totalTokens: 1800 },
      offset: -880,
    }),
  ];

  const strict = [
    user("r1", "Summarize the deploy notes in lib/notes/deploy.md.", -700),
    assistant("r2", {
      thinking:
        "Read-only mode: I can read lib/notes/deploy.md directly; no shell or write tools are granted.",
      text:
        "The deploy notes describe `make sync` (config/lib push and key slice) and `make update` (float + doctor-certified deploy with auto-rollback). Kept files and UI saves are mirrored host-side by `make pull`.",
      model: "Default",
      usage: { totalTokens: 900 },
      offset: -680,
    }),
  ];

  const write = [
    user("w1", "Draft the deploy runbook for the host operator.", -600),
    assistant("w2", {
      thinking:
        "The runbook should stay procedural and avoid quoting any key values.",
      text:
        "Deploy runbook draft saved to outbox/runbook-draft.md — it covers the one-time portcullis install, `make sync`, and `make update` with rollback.",
      tools: [
        {
          id: "call_prose1",
          name: "write_prose",
          arguments: { path: "outbox/runbook-draft.md", audience: "host operator" },
        },
      ],
      model: "Writer",
      usage: { totalTokens: 1500 },
      offset: -580,
    }),
    toolResult("w3", "call_prose1", "write_prose", "wrote 9000 bytes to outbox/runbook-draft.md", -560),
  ];

  return new Map([
    ["s-demo", demo],
    ["s-dialog", dialog],
    ["s-strict", strict],
    ["s-write", write],
    ["s-idle", []],
  ]);
}

function buildFiles() {
  const now = Math.floor(Date.now() / 1000);
  function file(sid, path, size, mtimeOffset, mime, stable = true) {
    return {
      path,
      size,
      mtime: now + mtimeOffset,
      sha256: mime === null
        ? null : sha256Hex(`outbox|${sid}|${path}|${size}|${mime}`),
      mime,
      stable,
    };
  }
  function upload(sid, name, size, mime, tsOffset) {
    return {
      name,
      sha256: sha256Hex(`upload|${sid}|${name}|${size}|${mime}`),
      size,
      mime,
      ts: now + tsOffset,
    };
  }
  const handoffNote = "finish the login and submit";
  const map = new Map([
    [
      "s-demo",
      {
        outbox: [
          file("s-demo", "deploy-report.md", 18432, -600, "text/markdown"),
          file("s-demo", "v2/routes.csv", 2048, -1200, "text/csv"),
          file("s-demo", "v2/diagram.png", 42000, -900, "image/png"),
          file("s-demo", "scratch.log", 9876, -30, null, false),
          file("s-demo", "summary.json", 640, -3600, "application/json"),
        ],
        uploads: [
          upload("s-demo", "brief.md", 4096, "text/markdown", -7200),
          upload("s-demo", "shots/board.png", 86400, "image/png", -5400),
          upload("s-demo", "shots/notes.txt", 1024, "text/plain", -5000),
        ],
      },
    ],
    [
      "s-dialog",
      {
        outbox: [
          file("s-dialog", "HANDOFF.md", Buffer.byteLength(handoffNote, "utf8"), -150, "text/markdown"),
          file("s-dialog", "job-postings.json", 6144, -200, "application/json"),
          file("s-dialog", "apply-checklist.md", 2048, -1800, "text/markdown"),
        ],
        uploads: [upload("s-dialog", "resume.pdf", 240000, "application/pdf", -2400)],
      },
    ],
    [
      "s-write",
      {
        outbox: [file("s-write", "runbook-draft.md", 9000, -100, "text/markdown")],
        uploads: [],
      },
    ],
    [
      "s-strict",
      {
        outbox: [],
        uploads: [upload("s-strict", "notes/brief.md", 2048, "text/markdown", -3000)],
      },
    ],
    [
      "s-idle",
      {
        outbox: [
          file("s-idle", "old-export.csv", 180000000, -1200000, "text/csv"),
        ],
        uploads: [],
      },
    ],
  ]);
  return map;
}

function buildKept(files) {
  const now = Math.floor(Date.now() / 1000);
  function sourceSha(sid, rel) {
    const row = (files.get(sid)?.outbox ?? []).find((x) => x.path === rel);
    if (!row) throw new Error(`kept fixture ${sid}/${rel} has no source outbox row`);
    return row.sha256;
  }
  const rows = [
    {
      path: "s-demo/deploy-report.md",
      size: 18432,
      mtime: now - 500,
      sha256: sourceSha("s-demo", "deploy-report.md"),
      mime: "text/markdown",
    },
    {
      path: "s-demo/v2/diagram.png",
      size: 42000,
      mtime: now - 400,
      sha256: sourceSha("s-demo", "v2/diagram.png"),
      mime: "image/png",
    },
    {
      path: "s-dialog/job-postings.json",
      size: 6144,
      mtime: now - 200,
      sha256: sourceSha("s-dialog", "job-postings.json"),
      mime: "application/json",
    },
    {
      path: "s-write/runbook-draft.md",
      size: 9000,
      mtime: now - 1000,
      sha256: sourceSha("s-write", "runbook-draft.md"),
      mime: "text/markdown",
    },
  ];
  return rows.sort((a, b) => b.mtime - a.mtime);
}

function buildLib(learnings) {
  const now = Math.floor(Date.now() / 1000);
  function ledgerRow(path, host) {
    const blob = renderLedgerBytes(learnings.installed[host] ?? []);
    return {
      path,
      size: blob.length,
      mtime: now - 172800,
      sha256: sha256Hex(blob),
      mime: "application/x-ndjson",
    };
  }
  const rows = [
    {
      path: "scripts/check.sh",
      size: 420,
      mtime: now - 2592000,
      sha256: null,
      mime: "text/x-shellscript",
    },
    {
      path: "notes/deploy.md",
      size: 2200,
      mtime: now - 1296000,
      sha256: null,
      mime: "text/markdown",
    },
    ledgerRow("jobs/apply/learnings/boards.example.jsonl", "boards.example"),
    ledgerRow("jobs/apply/learnings/jobs.example.jsonl", "jobs.example"),
  ];
  return rows.sort((a, b) => b.mtime - a.mtime);
}

function buildLearnings() {
  const now = Math.floor(Date.now() / 1000);
  const base = {
    ts: now - 3600,
    last_seen: now - 1200,
    hits: 1,
    decided_at: null,
    session_live: true,
  };
  const fact = (fields) => ({ ...fields, id: entryId(fields.verified, fields.because) });
  const pending = [
    {
      ...base,
      host: "boards.example",
      title: "Board commits only on Enter",
      verified: "click('button[data-action=commit]') then press Enter",
      because: "the save button fires but the form only submits on Enter, seen on retry",
      board: "boards.example/jobs",
      job: "job-4421",
      url: "https://boards.example/jobs/4421",
      seen: "2026-12-27",
      sid: "s-dialog",
      hits: 2,
      status: "pending",
    },
    {
      ...base,
      host: "boards.example",
      title: "Saved state hides behind aria-live",
      verified: "waitFor selector('[aria-live=\"status\"]')",
      because: "the 200 response does not mean the posting was saved",
      board: "boards.example/jobs",
      job: "job-4421",
      url: "https://boards.example/jobs/4421",
      seen: "2026-12-27",
      sid: "s-demo",
      status: "pending",
    },
    {
      ...base,
      host: "jobs.example",
      title: "Login redirect strips query",
      verified: "open('/jobs?page=2') after login",
      because: "auth redirect drops query params after login",
      board: "jobs.example",
      job: "job-9003",
      url: "https://jobs.example/jobs/9003",
      seen: "2026-12-27",
      sid: "s-dialog",
      hits: 3,
      status: "pending",
    },
    {
      ...base,
      host: "jobs.example",
      title: "Apply form re-renders on file attach",
      verified: "attach file then re-read form fields (rcf3211)",
      because: "attaching a file resets the select fields",
      board: "jobs.example",
      job: "job-9003",
      url: "https://jobs.example/jobs/9003",
      seen: "2026-12-27",
      sid: "s-dialog",
      status: "pending",
    },
  ].map(fact);
  const installed = {
    "boards.example": [
      {
        host: "boards.example",
        title: "Board commits only on Enter",
        verified: "click('button[data-action=commit]') then press Enter",
        because: "the save button fires but the form only submits on Enter",
        board: "boards.example/jobs",
        job: "job-4421",
        url: "https://boards.example/jobs/4421",
        seen: "2026-12-20",
      },
      {
        host: "boards.example",
        title: "Board list virtualizes rows",
        verified: "scroll to row before clicking",
        because: "only visible rows have DOM nodes",
        board: "boards.example/jobs",
        job: "job-4421",
        url: "https://boards.example/jobs/4421",
        seen: "2026-12-20",
      },
    ].map(fact),
    "jobs.example": [
      {
        host: "jobs.example",
        title: "Login redirect strips query",
        verified: "open('/jobs?page=2') after login",
        because: "auth redirect drops query params",
        board: "jobs.example",
        job: "job-9003",
        url: "https://jobs.example/jobs/9003",
        seen: "2026-12-18",
      },
    ].map(fact),
  };
  for (const entries of Object.values(installed)) {
    entries.sort((a, b) => (a.id < b.id ? -1 : a.id > b.id ? 1 : 0));
  }
  const decided = [
    {
      ...base,
      host: "boards.example",
      title: "Board list virtualizes rows",
      verified: "scroll to row before clicking",
      because: "only visible rows have DOM nodes",
      board: "boards.example/jobs",
      job: "job-4421",
      url: "https://boards.example/jobs/4421",
      seen: "2026-12-20",
      sid: "s-dialog",
      status: "accepted",
      decided_at: now - 172800,
      session_live: true,
    },
    {
      ...base,
      host: "jobs.example",
      title: "Login redirect strips query",
      verified: "open('/jobs?page=2') after login",
      because: "auth redirect drops query params",
      board: "jobs.example",
      job: "job-9003",
      url: "https://jobs.example/jobs/9003",
      seen: "2026-12-18",
      sid: "s-strict",
      status: "accepted",
      decided_at: now - 172800,
      session_live: true,
    },
    {
      ...base,
      host: "boards.example",
      title: "Board commits only on Enter",
      verified: "click('button[data-action=commit]') then press Enter",
      because: "the save button fires but the form only submits on Enter",
      board: "boards.example/jobs",
      job: "job-4421",
      url: "https://boards.example/jobs/4421",
      seen: "2026-12-20",
      sid: "s-released",
      status: "accepted",
      decided_at: now - 172800,
      session_live: false,
    },
    {
      ...base,
      host: "jobs.example",
      title: "Apply URL uses old host",
      verified: "open('/apply/9003')",
      because: "the old host redirects to a dead page",
      board: "jobs.example",
      job: "job-9003",
      url: "https://jobs.example/jobs/9003",
      seen: "2026-12-17",
      sid: "s-dialog",
      status: "rejected",
      decided_at: now - 172800,
      session_live: true,
    },
  ].map(fact);
  return {
    learnings: [...pending, ...decided],
    installed,
    counts: {
      pending: pending.length,
      accepted: decided.filter((r) => r.status === "accepted").length,
      rejected: decided.filter((r) => r.status === "rejected").length,
    },
  };
}

function buildBrowser() {
  const CDP_BASE = BROWSER_CDP_BASE;
  const VNC_BASE = BROWSER_VNC_BASE;
  function slotIndex(slot) {
    const m = /^slot(\d+)$/.exec(slot);
    return m ? Number(m[1]) : 0;
  }
  function status(sid, slot, up, extra = {}) {
    const index = slotIndex(slot);
    const cdpPort = CDP_BASE + index;
    const vncPort = VNC_BASE + index;
    return {
      session_id: sid,
      wanted: true,
      up,
      slot,
      display: index,
      cdp_port: cdpPort,
      vnc_port: vncPort,
      cdp_url: `http://127.0.0.1:${cdpPort}`,
      cdp: { answering: up, browser: up ? "Chrome/158" : null },
      window: up ? { width: 1440, height: 900, windowState: "normal" } : null,
      screen: up ? { width: 1920, height: 1080 } : null,
      vnc_port_open: up,
      xvfb_socket: up,
      processes: up ? 3 : 0,
      profile: {
        path: `${GUEST_STATE_ROOT}/browser/${slot}/profile`,
        exists: true,
        files: 412,
        bytes: 18874112,
        age_days: 2,
        durable: true,
      },
      golden: {
        path: `${GUEST_STATE_ROOT}/browser/golden`,
        exists: true,
        entries: 6,
        mode: 448,
        owner: "browser",
      },
      log: `${GUEST_STATE_ROOT}/browser/${slot}/browser.log`,
      handoff: null,
      watching: false,
      subject: null,
      problems: [],
      ...extra,
    };
  }
  return new Map([
    ["s-demo", status("s-demo", "slot3", true)],
    [
      "s-dialog",
      status("s-dialog", "slot7", true, {
        window: { width: 1920, height: 1080, windowState: "maximized" },
        handoff: "finish the login and submit",
        watching: true,
        subject: { url: "https://boards.example/jobs/4421", title: "Job board — Apply" },
      }),
    ],
  ]);
}

function buildDialogs() {
  return new Map([
    [
      "s-dialog",
      {
        dialogs: [
          {
            id: "dlg-1",
            method: "select",
            title: "Choose the job board source",
            message:
              "The board has two listings; which one should the agent scrape?",
            options: ["boards.example/jobs", "jobs.example/openings"],
          },
        ],
      },
    ],
  ]);
}

function buildUsage(sessions, files, kept, lib, browser, configVersions = []) {
  const now = Math.floor(Date.now() / 1000);
  // transcript sizes are fixture-only (one jsonl per session); every byte
  // below is derived from the same rows the screens render, and the accounting
  // follows app/delivery/usage.py: blobs billed first, hardlinks 0 extra bytes,
  // repo-pushed library files their own bytes, duplicates in shared_bytes.
  const sessionBytes = {
    "s-demo": 2200000,
    "s-dialog": 4100000,
    "s-strict": 1000000,
    "s-write": 3000000,
    "s-idle": 500000,
  };
  const areas = {
    blobs: { bytes: 0, files: 0 },
    browser: { bytes: 0, files: 0 },
    config: { bytes: CONFIG_BYTES * configVersions.length,
      files: CONFIG_FILES * configVersions.length },
    inbox: { bytes: 0, files: 0 },
    keep: { bytes: 0, files: 0 },
    lib: { bytes: 0, files: 0 },
    outbox: { bytes: 0, files: 0 },
    scratch: { bytes: 0, files: 0 },
    sessions: { bytes: 0, files: 0 },
    staging: { bytes: 0, files: 0 },
  };
  const by_session = {};
  const blobs = new Map();
  let dupBytes = 0;
  const addBlob = (r) => {
    const key = `${r.sha256}|${r.size}`;
    if (!blobs.has(key)) blobs.set(key, r.size);
  };
  for (const s of sessions) {
    const f = files.get(s.id) ?? { outbox: [], uploads: [] };
    const outboxBytes = f.outbox.reduce((n, x) => n + x.size, 0);
    const uploadBytes = f.uploads.reduce((n, x) => n + x.size, 0);
    const outboxFiles = f.outbox.length;
    const uploadFiles = f.uploads.length;
    const transcriptFiles = s.session_file ? 1 : 0;
    const sessionsBytes = sessionBytes[s.id] ?? 0;
    areas.sessions.bytes += sessionsBytes;
    areas.sessions.files += transcriptFiles;
    areas.outbox.bytes += outboxBytes;
    areas.outbox.files += outboxFiles;
    // uploads are blobs; the inbox hardlink counts files and duplicate bytes
    for (const u of f.uploads) {
      addBlob(u);
      areas.inbox.files += 1;
      dupBytes += u.size;
    }
    const entry = { files: outboxFiles + uploadFiles + transcriptFiles };
    if (sessionsBytes) entry.sessions = sessionsBytes;
    if (outboxBytes) entry.outbox = outboxBytes;
    if (uploadBytes) entry.inbox = uploadBytes;
    by_session[s.id] = entry;
  }
  // kept shelf rows are hardlinks to their blob: no extra shelf bytes
  for (const r of kept) {
    addBlob(r);
    areas.keep.files += 1;
    dupBytes += r.size;
  }
  // a repo-pushed library file is its own bytes (sha null); a saved or
  // published ledger row is a blob link (sha non-null)
  for (const r of lib) {
    areas.lib.files += 1;
    if (r.sha256) {
      addBlob(r);
      dupBytes += r.size;
    } else {
      areas.lib.bytes += r.size;
    }
  }
  areas.blobs.files = blobs.size;
  areas.blobs.bytes = [...blobs.values()].reduce((n, b) => n + b, 0);
  for (const b of browser.values()) {
    if (b?.profile?.exists) {
      areas.browser.bytes += b.profile.bytes;
      areas.browser.files += b.profile.files;
    }
  }
  areas.browser.bytes += GOLDEN_BYTES;
  areas.browser.files += GOLDEN_FILES;
  return {
    areas,
    by_session,
    // what dedup saved: bytes referenced more than once, stored once
    shared_bytes: dupBytes,
    loose_bytes: 0,
    fs: {
      total: 120000000000,
      free: 80000000000,
      used: 40000000000,
    },
    at: now,
    gc_idle_days: 14,
  };
}

function buildSessionCapabilities(sessions, caps, defaultTools) {
  const map = new Map();
  for (const s of sessions) {
    const g = s.capabilities;
    const atoms = (g?.capabilities ?? [])
      .map((id) => caps.atoms.get(id))
      .filter(Boolean);
    map.set(s.id, sessionCapabilitiesPayload({
      sid: s.id,
      grant: g,
      atoms,
      caps,
      defaultTools,
      configVersion: s.config_version,
      sessionFile: s.session_file,
      live: !!s.live_process,
      respawned: !!s.respawned,
    }));
  }
  return map;
}

export function buildFixtures() {
  const caps = buildCapabilities();
  const catalog = buildCatalog();
  const oldCatalog = buildOldCatalog(catalog);
  const configVersions = [CONFIG_VERSION, OLD_CONFIG_VERSION];
  const settings = readJson("settings.json");
  const defaultTools = settings.defaultTools ?? [];
  const files = buildFiles();
  const kept = buildKept(files);
  const learnings = buildLearnings();
  const lib = buildLib(learnings);
  const browser = buildBrowser();
  const now = Math.floor(Date.now() / 1000);
  const rows = [
    {
      id: "s-demo",
      display_name: "Deploy router config",
      named: true,
      slot: "slot3",
      state: "live",
      busy: false,
      stable: false,
      capabilities: grantFor(caps, "browser"),
      read_only: false,
      browser: true,
      browser_handoff: null,
      interrupted: false,
      session_file: `${GUEST_STATE_ROOT}/sessions/s-demo/s-demo.jsonl`,
      config_version: CONFIG_VERSION,
      model: { provider: "omnissiah", modelId: "default", name: "Default" },
      update_waiting: false,
      new_extensions: [],
      learnings_pending: 1,
      last_activity: now - 90,
      live_process: true,
      dialogs_pending: 0,
    },
    {
      id: "s-dialog",
      display_name: "Scrape job board",
      named: true,
      slot: "slot7",
      state: "live",
      busy: true,
      stable: false,
      capabilities: grantFor(caps, "browser"),
      read_only: false,
      browser: true,
      browser_handoff: "finish the login and submit",
      interrupted: false,
      session_file: `${GUEST_STATE_ROOT}/sessions/s-dialog/s-dialog.jsonl`,
      config_version: CONFIG_VERSION,
      model: { provider: "omnissiah-tp2", modelId: "Qwen4-35B", name: "Qwen4-35B @ tp2" },
      update_waiting: false,
      new_extensions: [],
      learnings_pending: 3,
      last_activity: now - 25,
      live_process: true,
      dialogs_pending: 1,
    },
    {
      id: "s-strict",
      display_name: "Research notes",
      named: true,
      slot: "slot11",
      state: "allocated",
      busy: false,
      stable: true,
      capabilities: grantFor(caps, "strict"),
      read_only: true,
      browser: false,
      browser_handoff: null,
      interrupted: false,
      session_file: `${GUEST_STATE_ROOT}/sessions/s-strict/s-strict.jsonl`,
      config_version: CONFIG_VERSION,
      model: null,
      update_waiting: false,
      new_extensions: [],
      learnings_pending: 0,
      last_activity: now - 14400,
      live_process: false,
      dialogs_pending: 0,
    },
    {
      id: "s-write",
      display_name: "Write deploy runbook",
      named: true,
      slot: "slot5",
      state: "live",
      busy: false,
      stable: false,
      capabilities: grantFor(caps, "normal"),
      read_only: false,
      browser: false,
      browser_handoff: null,
      interrupted: false,
      session_file: `${GUEST_STATE_ROOT}/sessions/s-write/s-write.jsonl`,
      config_version: CONFIG_VERSION,
      model: { provider: "omnissiah-writer", modelId: "Writer", name: "Writer" },
      update_waiting: true,
      new_extensions: ["write-prose"],
      learnings_pending: 0,
      last_activity: now - 7200,
      live_process: true,
      dialogs_pending: 0,
    },
    {
      id: "s-idle",
      display_name: "",
      named: false,
      slot: "slot14",
      state: "allocated",
      busy: false,
      stable: false,
      capabilities: grantFor(caps, "normal", OLD_CONFIG_VERSION),
      read_only: false,
      browser: false,
      browser_handoff: null,
      interrupted: false,
      session_file: `${GUEST_STATE_ROOT}/sessions/s-idle/s-idle.jsonl`,
      config_version: OLD_CONFIG_VERSION,
      model: null,
      update_waiting: false,
      new_extensions: [],
      learnings_pending: 0,
      last_activity: now - 13.5 * 86400,
      live_process: false,
      dialogs_pending: 0,
    },
  ].sort((a, b) => b.last_activity - a.last_activity);

  return {
    caps,
    catalog,
    oldCatalog,
    configVersions,
    defaultTools,
    sessions: rows,
    messages: buildMessages(),
    files,
    kept,
    lib,
    learnings,
    browser,
    dialogs: buildDialogs(),
    usage: buildUsage(rows, files, kept, lib, browser, configVersions),
    sessionCapabilities: buildSessionCapabilities(rows, caps, defaultTools),
    nextSessionSeq: 1,
  };
}
