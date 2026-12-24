// Shared API types.

/** A session's recorded capability grant. */
export interface CapabilityGrant {
  capabilities: string[];
  // null: the tools the granted atoms name (an explicit --tools);
  // "*": no --tools, so the config's defaultTools own the selection.
  tools: "*" | null;
  prompt: string | null;
  browser: boolean;
  lib: boolean;
  preset: string | null;
  catalogue_sha: string;
}

// One capability atom, from the ACTIVE config's catalogue.
export interface CapabilityAtom {
  id: string;
  title: string;
  doc: string;
  tools: string[];
  requires: string[];
  skills: string[];
  extensions: string[];
  env: string[];
  browser: boolean;
  lib: boolean;
}

export interface CapabilityGroup {
  id: string;
  capabilities: CapabilityAtom[];
}

// A saved capability set: shipped (origin "repo") or human-saved.
export interface Preset {
  id: string;
  title: string;
  doc: string;
  tools: "*" | null;
  capabilities: string[];
  prompt: string | null;
  origin: string;
  sha: string;
}

export interface CapabilitiesResp {
  config_version: string | null;
  catalogue_sha: string;
  // which set a session with no choice gets
  default_preset: string | null;
  // the prompt file names this config version carries
  prompts: string[];
  read_only_tools: string[];
  groups: CapabilityGroup[];
  presets: Preset[];
}

// GET /sessions/{sid}/capabilities: the session's grant plus the executed
// argv while its process is live (null when it is not).
export interface SessionCapabilities {
  session_id: string;
  preset: string | null;
  sha: string;
  catalogue_sha: string;
  capabilities: { id: string; title: string; group: string; doc: string }[];
  tools: {
    mode: "inherit" | "allowlist";
    declared: string[];
    granted_but_not_declared: string[];
  };
  extensions: string[];
  skills: string[];
  prompt: string | null;
  env: string[];
  browser: boolean;
  lib: boolean;
  mcp: boolean;
  missing_extensions: string[];
  argv: string[] | null;
}

export interface SessionRow {
  id: string;
  display_name: string | null;
  // the display name is settled (a human's at create/rename, or the one the
  // server's forked namer landed): the namer names an unnamed session once,
  // and never again after that
  named: boolean;
  slot: string; // the static slot this session pins
  state: string; // allocated | live | draining | cleaning | free
  busy: boolean; // a run is in flight (server: driver.run_active)
  stable: boolean;
  capabilities: CapabilityGrant;
  // the server's verdict on the grant: its derived tool surface is the
  // read-only builtins only (never true for a "*" inherit grant)
  read_only: boolean;
  browser: boolean; // derived from the grant
  browser_handoff: string | null; // the agent asked for a human on the browser
  interrupted: boolean;
  session_file: string | null;
  config_version: string | null;
  // the model the live process is on; null for an offline row
  model: ModelSel | null;
  update_waiting: boolean;
  new_extensions: string[];
  // this session's unanswered field notes
  learnings_pending: number;
  last_activity: number | null;
  live_process: boolean;
  dialogs_pending: number; // extension dialogs waiting on the human
}

// GET /sessions/{sid}/browser: what a human needs before tapping in. Every
// field is derived from the live slot (ports, sockets, the profile on disk) —
// nothing cached, so one fetch on open plus one per browser event is the whole
// cost (no polling).
export interface BrowserStatus {
  session_id: string;
  wanted: boolean; // the session was created with a browser
  up: boolean; // chromium is answering on its CDP port
  slot: string;
  display: number;
  cdp_port: number;
  vnc_port: number;
  cdp_url: string;
  cdp: { answering: boolean; browser: string | null };
  /** the main window's live bounds, when CDP answers */
  window: { width: number; height: number; windowState: string } | null;
  /** the framebuffer this stack was started at, when known */
  screen: { width: number; height: number } | null;
  vnc_port_open: boolean;
  xvfb_socket: boolean;
  processes: number;
  profile: {
    path: string;
    exists: boolean;
    files: number;
    bytes: number;
    /** how stale the slot's logins look — the hand-over-vs-wipe meter
        (the profile directory's mtime) */
    age_days: number | null;
    /** durable: release() keeps it, a human wipe is the only deletion */
    durable: boolean;
  };
  /** `entries` is the top-level count: ensure_golden makes the directory on
   any guest, so `exists` says nothing about whether the seed holds logins. */
  golden: { path: string; exists: boolean; entries: number; mode: number | null; owner: string | null };
  log: string;
  handoff: string | null;
  /** a viewer is being fed frames of the agent's tab right now */
  watching: boolean;
  /** which tab those frames come from (Chrome has no "front tab" answer: this is
   * the newest page tab, and it is named on every frame for that reason) */
  subject: { url: string; title: string } | null;
  problems: string[];
}

/** What the session stream carries per rendered frame: the pointer, never the
 * bytes. `seq` names a frame held in RAM for two generations. */
export interface FramePointer {
  seq: number;
  /** the cast's generation: a re-created cast restarts its seq at 1, so the
   *  viewer resets its bookkeeping on a higher gen and drops a lower one */
  gen: number;
  w: number;
  h: number;
  bytes: number;
  url: string;
  title: string;
}

export interface ToolCall {
  id: string;
  name: string;
  arguments: Record<string, unknown>;
  // projected away by the server (this subscriber did not ask for the
  // body): the size is here, the body is one expand away
  arguments_chars?: number;
  arguments_omitted?: boolean;
}

/** One content part's slot in an assistant message's real order: `chars`
 * is the part's size (blocks.ts), tool blocks carry no id — the k-th
 * tool block IS the k-th tool call. `index` is pi's contentIndex on the
 * blocks the stream builds — the attribution key; the wire never
 * carries it. */
export type MsgBlock =
  | { kind: "text"; chars: number; index?: number }
  | { kind: "thinking"; chars: number; index?: number }
  | { kind: "tool"; index?: number };

/** One picture a tool output carried — what the agent looked at when it
 * read an image. `data` is the base64 body, and it rides only for a
 * subscriber that asked for tool bodies: a collapsed panel gets the meter
 * (mime + decoded size) and the expand is what buys the bytes. */
export interface ToolImage {
  mime: string;
  bytes: number;
  data?: string;
}

export interface Msg {
  id: string;
  parent_id: string | null;
  timestamp: string | null;
  role: "user" | "assistant" | "tool_result" | "compaction";
  text: string;
  thinking: string;
  thinking_signature: string;
  // empty with *_omitted set = the body was not streamed to this
  // subscriber; *_chars is its size
  thinking_chars?: number;
  thinking_omitted?: boolean;
  tool_calls: ToolCall[];
  // the assistant message's content parts in pi's order — assistant
  // rows only (blocks.ts)
  blocks?: MsgBlock[];
  tool_call_id?: string;
  tool_name?: string;
  is_error?: boolean;
  result?: string;
  result_chars?: number;
  result_omitted?: boolean;
  // the pictures in that output (a row with no `data` is a withheld one:
  // the meter rode, the bytes are one expand away)
  images?: ToolImage[];
  images_omitted?: boolean;
  // a compaction row: the branch's position marker, summary withheld
  // unless the subscriber asked (it has no checkbox — click only)
  summary?: string;
  summary_chars?: number;
  summary_omitted?: boolean;
  tokens_before?: number;
  model?: string;
  usage?: Record<string, unknown>;
}

export interface MessagesResp {
  leaf_id: string | null;
  cursor: number; // hub event id at snapshot time (SSE ?after=cursor)
  messages: Msg[];
  // the model in effect: the live process's own, or the branch's last
  // model_change when it is dead; null = the config default runs
  model: ModelSel | null;
}

// A row as the CHAT holds it: the wire's ``Msg`` plus the render key the
// browser mints. ``uid`` is never sent and never received — it belongs to
// the view, not to the contract: a live row's id is not its identity, and
// remounting the row would throw away its open panels' DOM, their scroll,
// and any thumbnail already decoded.
export type Row = Msg & { uid?: string };

// --- models: a catalog per config version; one selection per session ---
// Entries mirror models.json (id); a selection mirrors pi (modelId) and is
// what a switch posts back. Named by provider+id — the same id sits under
// several providers.
export interface ModelEntry {
  provider: string;
  id: string;
  name: string;
  input: string[];
  contextWindow: number | null;
  maxTokens: number | null;
}

export interface ModelSel {
  provider: string;
  modelId: string;
  name: string | null;
}

export interface ModelCatalog {
  version: string; // the config version this catalog belongs to
  default: ModelEntry | null;
  models: ModelEntry[];
}

export const modelKey = (m: ModelEntry | ModelSel): string =>
  "id" in m ? `${m.provider}/${m.id}` : `${m.provider}/${m.modelId}`;

export interface OutboxFile {
  path: string;
  size: number;
  mtime: number;
  sha256: string | null; // null while the background hash runs
  mime: string | null; // null until the same background pass lands (the UI reads it only to decide whether a row is a picture; downloads get the blocking value)
  // false while the agent is probably still writing it (a METER: an unstable
  // file downloads the same; the badge only tells you what you are about to
  // catch mid-write)
  stable?: boolean;
}

// A file-change delta from the server's sweep — the only thing the file
// lists consume after their first fetch (the UI never polls them).
export interface FilesChanged {
  added: OutboxFile[];
  changed: OutboxFile[];
  removed: string[];
  at: number;
}

export interface UploadRow {
  // the path the file LANDED under: a folder upload keeps its tree
  // ("photos/a.jpg"), a single file is its name ("a.jpg")
  name: string;
  sha256: string;
  size: number;
  mime: string;
  ts: number;
}

export interface FilesResp {
  outbox: OutboxFile[];
  uploads: UploadRow[];
}

// --- the kept shelf (bytes a human chose to keep past a session) ------
export interface KeepRow {
  path: string; // relpath under the shelf, e.g. "s1/report.md"
  size: number;
  mtime: number;
  sha256?: string | null; // the store's name for the bytes; null while the background hash runs
  mime: string;
}

export interface KeptResp {
  keep: KeepRow[];
}

// --- the shared library (lib/): human-curated, mounted read-only into
// every session's workdir; the agent reads it, humans save into it ------
export interface LibRow {
  path: string; // relpath under lib, e.g. "scripts/foo.sh"
  size: number;
  mtime: number;
  sha256?: string | null; // the store's name for the bytes (a save is a blob link); null for a repo-pushed file — the listing never hashes it
  mime: string;
}

export interface LibResp {
  lib: LibRow[];
}

// --- the learning queue (the agent proposes; a human's accept installs) --
// One verified field note: `verified` is a runnable command or selector,
// `because` the failure it avoids. The pair is the fact; its hash is the id.
export interface LearningEntry {
  id: string;
  host: string;
  title: string;
  verified: string;
  because: string;
  board: string;
  job: string;
  url: string;
  seen: string;
}

export interface LearningRow extends LearningEntry {
  sid: string; // the session that reported it last (open it for context)
  ts: number;
  last_seen: number;
  hits: number; // DISTINCT sessions that reported this fact
  status: "pending" | "accepted" | "rejected";
  decided_at: number | null;
  // the row outlives the session that found it; a gone session has no page
  session_live: boolean;
  // flags the server computed for a pending row: already installed, a
  // re-phrasing of an installed note, or already said by the board notes
  already?: string;
  duplicate_of?: string;
  known_from?: string;
}

export interface LearningCounts {
  pending: number;
  accepted: number;
  rejected: number;
}

export interface LearningsResp {
  learnings: LearningRow[];
  // the installed store, per host: what an accept will merge into
  installed: Record<string, LearningEntry[]>;
  counts: LearningCounts;
}

// What a write answered. `files` is one entry per host whose ledger moved
// (wrote=false: the accept changed nothing); `freed` is the bytes the
// library gave back (a prune shrinks or removes the file, an accept grows it).
export interface LearningsWriteResp {
  accepted?: string[];
  rejected?: string[];
  pending?: string[];
  notes?: string[];
  missing?: string[];
  files?: { path: string; entries: number; wrote: boolean; sha256?: string; size?: number; freed?: number; moved_out?: number; pruned?: number; answered?: boolean }[];
  counts?: LearningCounts;
}

// --- state-volume byte meters (a report, never a limit) ---------------
export interface UsageArea {
  bytes: number;
  files: number;
}

export interface UsageResp {
  areas: Record<string, UsageArea>;
  by_session: Record<string, Record<string, number>>;
  shared_bytes: number;
  loose_bytes: number;
  fs: { total?: number; free?: number; used?: number };
  at: number;
  // the idle-GC threshold the server is running: shown next to a session's
  // bytes so "pin it or lose it" is visible before it happens
  gc_idle_days?: number | null;
}

// --- extension dialogs (the run blocks until the human answers or
// aborts; the dialog dies with the process) ---

export interface ExtensionDialog {
  id: string;
  method: "select" | "confirm" | "input" | "editor";
  title?: string;
  message?: string;
  options?: string[];
  placeholder?: string;
  prefill?: string;
  timeout?: number; // ms; pi auto-resolves with undefined when it elapses
}

export interface DialogsResp {
  dialogs: ExtensionDialog[];
}

// --- SSE (the live tail; the UI NEVER replays — it fetches, then
// follows events from the snapshot cursor; the browser's EventSource
// re-sends Last-Event-ID on reconnect, so a dropped phone loses
// nothing) ---

export type SseHandler = (name: string, data: unknown, id: number | null) => void;
