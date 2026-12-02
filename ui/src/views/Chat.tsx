import { useCallback, useEffect, useLayoutEffect, useRef, useState } from "react";
import { Link, useNavigate, useParams } from "react-router-dom";
import * as api from "../api";
import type {
  ExtensionDialog,
  FilesChanged,
  Msg,
  ModelCatalog,
  ModelEntry,
  ModelSel,
  SessionRow,
  ToolCall,
} from "../types";
import { modelKey } from "../types";
import Message from "../components/Message";
import Files, { type FileEvent } from "../components/Files";
import { BrowserPanel } from "../components/Browser";
import { FrameThumb, useFrames } from "../components/Frames";
import Dialogs from "../components/Dialogs";
import ModelPicker from "../components/ModelPicker";
import { fmtBytes } from "../format";

// ---- client settings (persisted locally; rendering-only) -------------
interface Settings {
  show_thinking: boolean;
  coalesce: number; // ms between render flushes (slow phones)
}
function loadSettings(): Settings {
  try {
    const raw = localStorage.getItem("servitor.settings");
    if (raw) return { show_thinking: true, coalesce: 150, ...JSON.parse(raw) };
  } catch {
    /* first run */
  }
  return { show_thinking: true, coalesce: 150 };
}

interface ToolLine {
  toolCallId: string;
  name: string;
  args: Record<string, unknown>;
  status: "running" | "done" | "error";
  result?: string;
  durationMs?: number;
}

// fingerprint for snapshot/live dedup (events carry no entry ids):
// role + text + thinking. A completed message already in the fetched
// snapshot is never appended twice.
function fp(m: { role: string; text: string; thinking: string }): string {
  return `${m.role}|${m.text}|${m.thinking}`;
}

// ---- per-session scroll position (restored after a re-attach) ---------
// tail: the human was at the latest — land at the bottom and keep
// following. pin: they read up — remember the message at the top of the
// viewport and where the top edge sat relative to its top (negative: in
// the gap above it). The anchor is a fingerprint, not an id: a re-attach
// re-fetches live messages under the transcript's ids, but a completed
// message's text does not change. The index is a hint, not the identity —
// the snapshot renders tool results as rows after the assistant row, so
// the anchor's index only ever shifts up; the restore takes the
// fingerprint match closest to it (a tie: the later row).
type ScrollPos =
  | { mode: "tail" }
  | { mode: "pin"; fp: string; index: number; offsetPx: number };

// the write gate is EXACT — a flush must converge disk to the current
// position (the 32px tolerance is onScroll's queueing gate, not this one)
function samePos(a: ScrollPos, b: ScrollPos): boolean {
  if (a.mode === "tail") return b.mode === "tail";
  if (b.mode === "tail") return false;
  return a.fp === b.fp && a.index === b.index && a.offsetPx === b.offsetPx;
}

const SCROLL_KEY = (sid: string) => `${api.SCROLL_KEY_PREFIX}${sid}`;

// The restore point is the DISK copy, written 250ms-throttled — every
// re-attach must be preceded by a flushPersist(), else an unflushed
// scroll restores up to 250ms stale.
function loadScrollPos(sid: string): ScrollPos {
  try {
    const raw = localStorage.getItem(SCROLL_KEY(sid));
    if (!raw) return { mode: "tail" };
    const p = JSON.parse(raw) as ScrollPos;
    if (
      p.mode === "pin" &&
      typeof p.fp === "string" &&
      Number.isInteger(p.index) &&
      p.index >= 0 &&
      Number.isFinite(p.offsetPx) &&
      // negative = the top edge sat in the gap/padding above the anchor
      // (bounded by the list's padding + gap + 8px straddle threshold)
      p.offsetPx >= -64
    )
      return p;
    if (p.mode === "tail") return p;
  } catch {
    /* private mode / corrupt: the latest is the safe default */
  }
  return { mode: "tail" };
}

// the anchor's fingerprint: a short hash of role + tool name + a bounded
// slice of the text/thinking, plus their full lengths. Raw text cannot sit
// in the persisted pin (a tool_result's text is the FULL result — the
// quota is shared), and the lengths keep a still-streaming anchor from
// matching its completed form. Collision-resistant, not unique: the index
// disambiguates twins.
function fnv1a(s: string): number {
  let h = 0x811c9dc5;
  for (let i = 0; i < s.length; i++) {
    h ^= s.charCodeAt(i);
    h = Math.imul(h, 0x01000193);
  }
  return h >>> 0;
}

function anchorFp(m: Msg): string {
  const t = m.text;
  const th = m.thinking;
  const h = fnv1a(`${m.role}|${m.tool_name ?? ""}|${t.slice(0, 512)}|${th.slice(0, 512)}`);
  return `${h}.${t.length}.${th.length}`;
}

// how close to the latest still counts as "at the latest" (px)
const NEAR_BOTTOM = 120;

let seq = 0;
const nextSeq = () => ++seq;

export default function Chat() {
  const { sid } = useParams<{ sid: string }>();
  const nav = useNavigate();
  const idRef = useRef(sid);
  idRef.current = sid;

  const [row, setRow] = useState<SessionRow | null>(null);
  const [msgs, setMsgs] = useState<Msg[]>([]);
  const [tools, setTools] = useState<ToolLine[]>([]);
  const [running, setRunning] = useState(false);
  // a send is in flight: the composer locks until it lands — a failure must
  // restore the message (a retry is a tap, not a retype), so typing during
  // the flight would be clobbered by the restore, and an Enter during the
  // flight would double-send
  const [sending, setSending] = useState(false);
  const [subview, setSubview] = useState<"chat" | "files" | "browser">("chat");
  // the last file-change from this session's stream, handed to the Files
  // view: a delta to fold in, or null meaning "revalidate" (the phone itself
  // deleted something, or the ring gapped). The Files view never polls.
  const [fileEv, setFileEv] = useState<FileEvent | null>(null);
  // bumped by the session stream's browser events: the browser panel's only
  // reason to ask the app for a status
  const [browserTick, setBrowserTick] = useState(0);
  // whether this viewer is on the live screen (the panel's RFB pipe is up):
  // while it is, the frame thumbnail would be a stale frame of what is
  // already filling the tab, so the ask pauses with it
  const [screenLinked, setScreenLinked] = useState(false);
  // bumped when this session's stream is back from uncertain server state:
  // a gap resync, or a transport reconnect — a restart can hide behind the
  // drop and resume with no gap at all (a fresh hub passes the stale cursor
  // before we are back), and in both cases the app's memory of the frames
  // ask is gone, so the frames hook re-tells it on this edge
  const [streamGen, setStreamGen] = useState(0);
  // the frames of the agent's tab, for the footer strip. Asked for, not
  // assumed: the hook holds the viewer's own preference; ON is automatic while
  // this viewer is looking and wants bytes, and OFF is the viewer's act —
  // unmount, a hidden tab and the real viewer up send nothing (a leaving
  // viewer is not a refusing one; the stream ends when the last watcher's
  // stream closes)
  const frames = useFrames(
    sid ?? "",
    // frames are asked for while this viewer is looking AND not staring at the
    // live screen: on the chat view the strip below the message bar is the
    // view of the tab; on the browser tab it is until the viewer links —
    // after that the screen below IS the thumbnail, and a stale frame beside
    // it is only wrong. The files tab shows no frame, so the ask pauses there
    // (silently — a pause is not an "off")
    !!row?.browser && subview !== "files" && !screenLinked,
    streamGen,
  );
  const [settings, setSettings] = useState<Settings>(loadSettings);
  const [composerPrefill, setComposerPrefill] = useState<string | null>(null);
  const [banner, setBanner] = useState<string | null>(null);
  const [closing, setClosing] = useState(false);
  const [dialogs, setDialogs] = useState<ExtensionDialog[]>([]);
  // one row per upload in this tab: progress is in LANDED bytes (what the
  // radio paid for), cancel is explicit, and a failed row keeps its File so
  // "retry" continues from the server's offset instead of starting over
  const [dropping, setDropping] = useState(false);
  const [jobs, setJobs] = useState<
    {
      id: string;
      name: string;
      total: number;
      sent: number;
      status: "uploading" | "done" | "failed" | "cancelled";
      error?: string;
    }[]
  >([]);
  const jobFiles = useRef<Record<string, File>>({});
  const jobTasks = useRef<Record<string, api.UploadTask>>({});
  const [pending, setPending] = useState<api.StagedRecord[]>([]);
  // the session's model: catalog (cached by version, never polled) + what
  // it runs now
  const [catalog, setCatalog] = useState<ModelCatalog | null>(null);
  const [msgModel, setMsgModel] = useState<ModelSel | null>(null);
  const [picking, setPicking] = useState(false);
  const [modelBusy, setModelBusy] = useState(false);
  const [modelErr, setModelErr] = useState<string | null>(null);

  const msgsRef = useRef<Msg[]>([]);
  msgsRef.current = msgs;
  const settingsRef = useRef(settings);
  settingsRef.current = settings;
  const queue = useRef<{ name: string; data: unknown }[]>([]);
  const flushTimer = useRef<number | null>(null);
  const unsubRef = useRef<(() => void) | null>(null);
  const runningRef = useRef(false);
  runningRef.current = running;

  // ---- scroll: follow the latest, or remember where the human read up ---
  // stickRef/posRef are refs, not state: the follow decision runs on every
  // streamed delta and must not re-render the list. restoreRef is the
  // one-shot position for the next full snapshot — a re-attach replaces
  // the transcript wholesale, so the old live view must not mix in first.
  const listRef = useRef<HTMLDivElement | null>(null);
  const stickRef = useRef(true);
  const posRef = useRef<ScrollPos>({ mode: "tail" });
  // what is on disk: seeded by the restore, updated by savePos on a
  // successful write (and skipped when the position is already there).
  // onScroll's persist threshold compares against this, not the previous
  // in-memory position — the latter would let a slow scroll drift
  // unboundedly from disk without ever queueing
  const savedPosRef = useRef<ScrollPos>({ mode: "tail" });
  const restoreRef = useRef<ScrollPos | null>(null);
  const landedRef = useRef(false);
  const persistTimer = useRef<number | null>(null);
  // the session whose snapshot actually landed this visit: only its
  // position may hit the disk — a visit that dies in the fetch window
  // still holds the reset default and would clobber a saved pin
  const realSidRef = useRef<string | null>(null);
  // true while a programmatic glide (jumpToBottom) is animating: its scroll
  // events are the animation passing, not the human reading — onScroll
  // swallows them (no pin, no atBottom flip). It ends on a backward move
  // (the human cut it off — the animation only moves down) or the bottom
  // reached. A silent gap is NOT a terminator: a slow frame on a struggling
  // phone is not a dead animation, and misreading it would pin mid-list;
  // a guard that outlives its animation is harmless
  const glidingRef = useRef(false);
  const glideLastY = useRef(0);
  // the fork's delayed re-attach. Cleared in the attach cleanup (unmount
  // OR sid change): idRef outlives unmount, so the timeout's
  // `idRef.current === sid` check alone would let a navigation within the
  // 500ms window open an EventSource no cleanup will ever close
  const forkTimer = useRef<number | null>(null);
  // set by send() (a prompt lands before the first snapshot) and by fork
  // (a scroll in the re-attach window points at the old branch): this
  // visit must end at the latest no matter what the saved pin says
  // (consumed by the restore branch of the layout effect)
  const forceTailRef = useRef(false);
  const [atBottom, setAtBottom] = useState(true);

  // sid is explicit where a write can outlive the render it came from
  // (the unmount cleanup: idRef already points at the NEW session by then,
  // and a stale write would stamp one session's position on another's key)
  const savePos = useCallback((s?: string) => {
    const sid = s ?? idRef.current;
    if (!sid || sid !== realSidRef.current) return;
    // if it is already on disk, done: no rewrite of identical bytes on
    // every send/jump/leave
    if (samePos(posRef.current, savedPosRef.current)) return;
    try {
      localStorage.setItem(SCROLL_KEY(sid), JSON.stringify(posRef.current));
      // only a write that landed counts as saved: a failed one (quota,
      // private mode) leaves the old value as the threshold
      savedPosRef.current = posRef.current;
    } catch {
      /* private mode: the position is simply not restored across a reload */
    }
  }, []);
  const queuePersist = useCallback(() => {
    if (persistTimer.current !== null) return;
    persistTimer.current = window.setTimeout(() => {
      persistTimer.current = null;
      savePos();
    }, 250);
  }, [savePos]);
  const flushPersist = useCallback(
    (s?: string) => {
      if (persistTimer.current !== null) {
        window.clearTimeout(persistTimer.current);
        persistTimer.current = null;
      }
      savePos(s);
    },
    [savePos],
  );

  // ---- live event application -----------------------------------------
  const applyEvent = useCallback((name: string, data: unknown) => {
    const d = (data ?? {}) as Record<string, any>;
    switch (name) {
      case "files_changed":
        setFileEv((c) => ({ seq: (c?.seq ?? 0) + 1, delta: d as unknown as FilesChanged }));
        break;
      case "file_kept":
        // the listing is untouched by a keep; what may go stale is a
        // kept-badge (a keep from another tab). The event carries the
        // source→shelf mapping (JSON detail), so the Files view sets the
        // badge with no fetch; the shelf it is showing still revalidates
        // for the new row (its size/mtime are not in the event)
        setFileEv((c) => ({
          seq: (c?.seq ?? 0) + 1,
          delta: null,
          kind: "file_kept",
          detail: typeof d.detail === "string" ? d.detail : undefined,
        }));
        break;
      case "lib_saved":
        // the listing is untouched by a save; what is missing is an in-lib
        // badge (a save from another tab). The event carries the source→lib
        // mapping (JSON detail), so the Files view sets the badge with no
        // fetch
        setFileEv((c) => ({
          seq: (c?.seq ?? 0) + 1,
          delta: null,
          kind: "lib_saved",
          detail: typeof d.detail === "string" ? d.detail : undefined,
        }));
        break;
      case "file_deleted":
      case "file_uploaded":
      case "file_renamed":
        // what changed is not in these events (they carry a name, not a row):
        // revalidate — an unchanged listing answers 304 for ~200 bytes
        setFileEv((c) => ({ seq: (c?.seq ?? 0) + 1, delta: null }));
        break;
      case "agent_start":
        setRunning(true);
        break;
      case "agent_settled":
        setRunning(false);
        break;
      case "model_changed": {
        // the switch is transcript state; the event carries provider/id.
        // The row refresh keeps the chip right while the process is live;
        // the snapshot value below keeps it right once the process dies
        // (offline, the chip falls back to the last snapshot's model)
        const detail = typeof d.detail === "string" ? d.detail : "";
        const slash = detail.indexOf("/");
        if (slash > 0) {
          setMsgModel({
            provider: detail.slice(0, slash),
            modelId: detail.slice(slash + 1),
            name: null,
          });
        }
        if (sid) void refreshRow(sid);
        break;
      }
      case "message_start": {
        const m = d.message ?? {};
        if (m.role === "assistant") {
          setMsgs((cur) => [
            ...cur,
            {
              id: `live-a-${nextSeq()}`,
              parent_id: null,
              timestamp: null,
              role: "assistant",
              text: "",
              thinking: "",
              thinking_signature: "",
              tool_calls: [],
            },
          ]);
        } else if (m.role === "user") {
          setMsgs((cur) => {
            const text =
              typeof m.content === "string"
                ? m.content
                : Array.isArray(m.content)
                  ? m.content
                      .filter((p: any) => p?.type === "text")
                      .map((p: any) => p.text)
                      .join("")
                  : "";
            const nm: Msg = {
              id: `live-u-${nextSeq()}`,
              parent_id: null,
              timestamp: null,
              role: "user",
              text,
              thinking: "",
              thinking_signature: "",
              tool_calls: [],
            };
            if (cur.some((x) => fp(x) === fp(nm))) return cur; // dedup
            return [...cur, nm];
          });
        }
        break;
      }
      case "message_update": {
        const ev = d.assistantMessageEvent ?? {};
        const usage = d.usage;
        setMsgs((cur) => {
          if (!cur.length) return cur;
          const i = cur.length - 1;
          const last = { ...cur[i] };
          if (last.role !== "assistant") return cur;
          const t = ev.type;
          if (t === "text_delta") last.text += ev.delta ?? "";
          else if (t === "thinking_delta") last.thinking += ev.delta ?? "";
          else if (t === "toolcall_start")
            last.tool_calls = [
              ...last.tool_calls,
              { id: ev.id ?? "", name: ev.toolName ?? "", arguments: {} },
            ];
          else if (t === "toolcall_delta" && last.tool_calls.length) {
            const tc = [...last.tool_calls];
            const j = tc.length - 1;
            tc[j] = {
              ...tc[j],
              arguments: { ...(tc[j].arguments as object), _raw: ((tc[j].arguments as any)._raw ?? "") + (ev.delta ?? "") },
            };
            last.tool_calls = tc;
          } else if (t === "toolcall_end" && last.tool_calls.length) {
            const tc = [...last.tool_calls];
            const j = tc.length - 1;
            tc[j] = {
              id: ev.toolCall?.id ?? tc[j].id,
              name: ev.toolCall?.name ?? tc[j].name,
              arguments: ev.toolCall?.arguments ?? tc[j].arguments,
            };
            last.tool_calls = tc;
          }
          if (usage) last.usage = usage;
          const next = [...cur];
          next[i] = last;
          return next;
        });
        break;
      }
      case "message_end": {
        const m = d.message ?? {};
        if (m.role === "assistant") {
          setMsgs((cur) => {
            const nm = mapMessage({ id: `live-end-${nextSeq()}`, message: m });
            if (!nm) return cur;
            // replace the trailing partial assistant slot (if any), else
            // append; dedup against the snapshot
            let arr = [...cur];
            if (arr.length && arr[arr.length - 1].role === "assistant" && arr[arr.length - 1].id.startsWith("live-a-")) {
              arr = arr.slice(0, -1);
            }
            if (arr.some((x) => fp(x) === fp(nm))) return cur;
            return [...arr, nm];
          });
        }
        break;
      }
      case "tool_execution_start":
        setTools((cur) => [
          ...cur,
          {
            toolCallId: d.toolCallId,
            name: d.toolName,
            args: d.args ?? {},
            status: "running",
          },
        ]);
        break;
      case "tool_execution_update":
        setTools((cur) =>
          cur.map((t) =>
            t.toolCallId === d.toolCallId && t.status === "running"
              ? { ...t, result: partialText(d.partialResult), status: "running" }
              : t,
          ),
        );
        break;
      case "tool_execution_end":
        setTools((cur) =>
          cur.map((t) =>
            t.toolCallId === d.toolCallId
              ? {
                  ...t,
                  status: d.isError ? "error" : "done",
                  result: resultText(d.result),
                  durationMs: d.durationMs,
                }
              : t,
          ),
        );
        break;
      case "extension_dialog":
      case "extension_dialog_answered":
      case "extension_dialog_resolved":
        // a dialog parked, was answered, or was resolved by pi on its
        // own (timeout/abort — the settle swept it): re-fetch the
        // pending set
        void refreshDialogs();
        break;
      case "browser_up":
      case "browser_down":
      case "browser_handoff":
        // the browser panel refetches its status on this tick; the row
        // carries the handoff note for the header chip. Nothing polls the
        // browser: these events are the only reason it is ever fetched.
        setBrowserTick((c) => c + 1);
        if (sid) void refreshRow(sid);
        break;
      case "browser_frame":
        // a pointer, not a picture: the bytes are fetched once, by seq
        frames.offer(d as any);
        break;
      case "browser_frame_off":
        // a viewer's off cleared the ask for everyone: the frames hook drops
        // its tell-mark (the next resume or stream edge re-tells) and the
        // panel re-fetches so the "filming …" line goes with the stream
        frames.askCleared();
        setBrowserTick((c) => c + 1);
        break;
      default:
        // started/respawned/idle_killed/...: refresh the row
        if (sid) void refreshRow(sid);
    }
  }, [sid]);

  const refreshRow = useCallback(async (s: string) => {
    try {
      const r = await api.getSession(s);
      if (idRef.current !== s) return; // navigated away during fetch
      setRow(r);
    } catch {
      /* session gone */
    }
  }, []);

  // the live row's value wins while the process runs; with it dead, the
  // snapshot's model (the transcript's last switch). The catalog supplies
  // the label — a replica names its host.
  const model: ModelSel | null = row?.live_process
    ? row.model ?? msgModel
    : msgModel;
  const modelLabel = (m: ModelSel | null): string => {
    const named =
      m && catalog ? catalog.models.find((x) => modelKey(x) === modelKey(m)) : null;
    return (
      named?.name ?? m?.name ?? m?.modelId ?? catalog?.default?.name ?? "model…"
    );
  };

  async function pickModel(m: ModelEntry) {
    const s = idRef.current;
    const gen = attachGen.current;
    if (!s || modelBusy) return;
    setModelBusy(true);
    setModelErr(null);
    try {
      const r = await api.setModel(s, m.provider, m.id);
      // the switch's answer is the chip's value (on a never-prompted session
      // it also creates the transcript); a navigation during the POST
      // supersedes it — the newer attach owns the new session's model state
      if (idRef.current === s && attachGen.current === gen) {
        setMsgModel(r.model);
        await refreshRow(s);
        setPicking(false);
      }
    } catch (e) {
      // the sheet stays open with the reason: the human picks another;
      // only stamp it while the sheet still belongs to this session
      if (idRef.current === s && attachGen.current === gen)
        setModelErr(String(e));
    } finally {
      setModelBusy(false);
    }
  }

  // the pending extension dialogs (the run blocks on these until a human
  // answers). The SSE event is only the notification — the full record
  // (options/prefill) comes from the API. 409 (no live process) means
  // nothing pending: a dialog dies with its child.
  const refreshDialogs = useCallback(async () => {
    const s = idRef.current;
    if (!s) return;
    try {
      const r = await api.getDialogs(s);
      if (idRef.current === s) setDialogs(r.dialogs);
    } catch {
      if (idRef.current === s) setDialogs([]);
    }
  }, []);

  // coalesced flush: batch event application to at most one render per
  // `coalesce` ms (slow phones); the queue drains fully each flush
  const scheduleFlush = useCallback(() => {
    if (flushTimer.current !== null) return;
    flushTimer.current = window.setTimeout(() => {
      flushTimer.current = null;
      const evs = queue.current;
      queue.current = [];
      for (const e of evs) applyEvent(e.name, e.data);
    }, Math.max(0, settingsRef.current.coalesce));
  }, [applyEvent]);

  // ---- attach: fetch (authoritative base) then follow the live tail ----
  // generation of the latest attach call: a re-attach (gap, visibility,
  // fork, sid change) supersedes an older one still in flight — a stale
  // fetch must not re-apply its snapshot or open a second stream for the
  // same session (events would apply twice, and tool starts have no dedup)
  const attachGen = useRef(0);
  const attach = useCallback(async () => {
    if (!idRef.current) return;
    const s = idRef.current;
    const gen = ++attachGen.current;
    unsubRef.current?.();
    // a re-attach (gap re-sync, fork) replaces the transcript wholesale:
    // drop the old stream's queued events, else a pending flush applies
    // them on top of the fresh snapshot
    queue.current = [];
    try {
      const m = await api.getMessages(s);
      if (gen !== attachGen.current) return; // superseded by a newer attach
      if (idRef.current !== s) return; // navigated away
      setMsgs(m.messages);
      // the branch's model; null = never switched (the config default runs)
      setMsgModel(m.model ?? null);
      // the snapshot renders completed tool results as rows: a live entry
      // whose result is already in it would re-render the call inside the
      // assistant row. The rest stays — a running tool's end event arrives
      // on the fresh stream from the cursor, and a done entry whose row is
      // not (yet) in the snapshot is still its only status line
      const settled = new Set<string>();
      for (const x of m.messages)
        if (x.role === "tool_result") settled.add(x.tool_call_id ?? "");
      setTools((cur) => cur.filter((t) => !settled.has(t.toolCallId)));
      // a full snapshot is the restore point: put the human back where the
      // tab last left them (or at the latest, the default)
      restoreRef.current = loadScrollPos(s);
      const r = await api.getSession(s);
      if (gen !== attachGen.current) return; // superseded by a newer attach
      if (idRef.current !== s) return; // navigated away during fetch
      setRow(r);
      // seed run state from the row, not the stream tail: agent_start/
      // agent_settled for a run already in flight fired before our cursor
      // and will not be redelivered
      setRunning(r.busy);
      // the catalog of the version this session runs — once per version,
      // never polled; on failure the chip keeps its default label
      void api
        .catalogFor(s, r.config_version)
        .then((c) => {
          if (idRef.current === s && attachGen.current === gen) setCatalog(c);
        })
        .catch(() => {});
      // a returning client is re-offered any still-pending dialog
      void refreshDialogs();
      unsubRef.current = api.subscribeEvents(
        s,
        m.cursor,
        (name, data) => {
          queue.current.push({ name, data });
          scheduleFlush();
        },
        () => {
          // the ring evicted past our position: re-fetch + re-attach
          // (never partial data) — and revalidate the file listing: its
          // deltas were in the evicted window and will not be re-published.
          // A restart may show itself here (a hub that never issued our
          // cursor) or as a gapless reconnect (a fresh hub passes the stale
          // cursor before we are back): the frames ask re-tells on both
          // edges
          flushPersist();
          void attach();
          setFileEv((c) => ({ seq: (c?.seq ?? 0) + 1, delta: null }));
          setStreamGen((c) => c + 1);
        },
        () => {
          // the stream dropped and came back (a hidden tab instead closes
          // its stream and re-attaches, so this is a visible tab only): a
          // restart can hide behind the drop and resume with no gap, and
          // the resume is continuous over the hole — only this edge knows
          // the server's memory of the frames ask may be gone: re-tell on
          // it
          setStreamGen((c) => c + 1);
        },
      );
    } catch (e) {
      if (gen !== attachGen.current) return; // superseded: the newer attach owns the error
      setBanner(String(e));
    }
  }, [scheduleFlush, flushPersist]);

  useEffect(() => {
    void attach();
    return () => {
      // invalidate any in-flight attach: on unmount nothing else stops a
      // resolving fetch — the gen is not bumped by anything else, and idRef
      // keeps the last rendered sid, so both guards would pass and it would
      // open a stream no cleanup will ever close
      attachGen.current++;
      unsubRef.current?.();
      if (flushTimer.current !== null) {
        // null it as well: a cleared-but-recorded id would trip
        // scheduleFlush's pending guard forever
        window.clearTimeout(flushTimer.current);
        flushTimer.current = null;
      }
      if (forkTimer.current !== null) {
        window.clearTimeout(forkTimer.current);
        forkTimer.current = null;
      }
      // leave with the position on disk, under this session's own key:
      // the pending throttled write would die with the component, and
      // idRef already moved on to the next session
      flushPersist(sid);
    };
  }, [attach, sid, flushPersist]);

  // A hidden tab holds its socket open (and the radio with it) — the cost
  // that matters. Close the stream when hidden; on show, re-attach from the
  // snapshot (fetch + cursor) and revalidate the file listing — the same
  // path a reconnect takes.
  useEffect(() => {
    const onVis = () => {
      if (document.hidden) {
        // the tab is leaving with the position possibly mid-capture — make
        // sure the throttled write has landed before the stream goes down
        flushPersist();
        unsubRef.current?.();
        unsubRef.current = null;
      } else {
        void attach();
        setFileEv((c) => ({ seq: (c?.seq ?? 0) + 1, delta: null }));
      }
    };
    document.addEventListener("visibilitychange", onVis);
    return () => document.removeEventListener("visibilitychange", onVis);
  }, [attach, flushPersist]);

  // Where the list lands. After a full snapshot: the restored position.
  // After a files→chat remount (scrollTop resets to 0): the in-memory one.
  // On every delta while following: hold the bottom — including the
  // running tool's partial result, which grows the last row without a
  // message delta. A pin is NOT re-applied on deltas — everything above
  // the anchor is completed and static, and the browser's own scroll
  // anchoring covers content edits above it.
  const place = (el: HTMLDivElement, p: ScrollPos) => {
    const ms = msgsRef.current;
    if (p.mode === "tail" || ms.length === 0) {
      stickRef.current = true;
      posRef.current = { mode: "tail" };
      setAtBottom(true);
      el.scrollTop = el.scrollHeight;
      return;
    }
    // the anchor usually sits at a HIGHER index than saved (the snapshot
    // renders tool results as rows after the assistant row): take the
    // fingerprint match closest to it, not one at or below
    let idx = -1;
    let best = Infinity;
    for (let j = 0; j < ms.length; j++) {
      if (anchorFp(ms[j]) !== p.fp) continue;
      const d = Math.abs(j - p.index);
      // a tie goes to the LATER row: the swap only shifts the anchor's
      // index up, so the higher twin is the moved one
      if (d <= best) {
        best = d;
        idx = j;
      }
    }
    if (idx < 0) {
      // the anchor is gone (a fork cut the branch) or was still streaming
      // when saved (its text grew): the latest is the only honest place;
      // persist so the dead pin does not re-fail on every later re-attach
      stickRef.current = true;
      posRef.current = { mode: "tail" };
      setAtBottom(true);
      el.scrollTop = el.scrollHeight;
      savePos();
      return;
    }
    const node = el.children[idx] as HTMLElement | undefined;
    if (!node) {
      stickRef.current = true;
      posRef.current = { mode: "tail" };
      setAtBottom(true);
      el.scrollTop = el.scrollHeight;
      savePos();
      return;
    }
    const top = Math.max(0, node.offsetTop + p.offsetPx);
    if (el.scrollHeight - top - el.clientHeight <= NEAR_BOTTOM) {
      // the pin now sits at the latest (the transcript shrank after the
      // save — compaction): land at the bottom and follow, else the pill
      // would show while the human is already there; persist so the stale
      // pin does not re-convert on the next re-attach
      stickRef.current = true;
      posRef.current = { mode: "tail" };
      setAtBottom(true);
      el.scrollTop = el.scrollHeight;
      savePos();
      return;
    }
    stickRef.current = false;
    setAtBottom(false);
    el.scrollTop = top;
  };

  useLayoutEffect(() => {
    if (subview !== "chat") {
      // the list unmounts: any running animation dies with it
      landedRef.current = false;
      glidingRef.current = false;
      return;
    }
    const el = listRef.current;
    if (!el) return;
    if (restoreRef.current) {
      // seed the on-disk tracker with what loadScrollPos returned, before
      // any force-tail conversion: the restore's own scroll event would
      // otherwise re-capture the pin and rewrite the value just read
      const fromDisk = restoreRef.current;
      savedPosRef.current = fromDisk;
      let r = fromDisk;
      restoreRef.current = null;
      if (r.mode === "pin" && forceTailRef.current)
        // the human spoke or forked before this snapshot landed — their
        // action already chose the latest; the saved pin must not yank
        // them back into history
        r = { mode: "tail" };
      forceTailRef.current = false;
      posRef.current = r;
      // this session's snapshot is applied (attach guarded idRef before
      // it landed): the position is real — persistence is allowed
      realSidRef.current = idRef.current ?? null;
      // place() hard-sets scrollTop (cancelling any running animation): a
      // stale guard would swallow the human's next scroll event
      glidingRef.current = false;
      place(el, r);
      landedRef.current = true;
      return;
    }
    if (!landedRef.current) {
      // the list (re)mounted with no pending restore: land on the
      // in-memory position
      place(el, posRef.current);
      landedRef.current = true;
      return;
    }
    if (stickRef.current && el.scrollTop + el.clientHeight + 1 < el.scrollHeight) {
      setAtBottom(true);
      // a glide is in flight: retarget it toward the grown bottom instead
      // of teleporting — the hard set would kill the animation, and the
      // delta's growth IS the new bottom
      if (glidingRef.current)
        el.scrollTo({ top: el.scrollHeight, behavior: "smooth" });
      else el.scrollTop = el.scrollHeight;
    }
    // place is re-created per render but reads only refs; msgs + tools +
    // subview are the real triggers
  }, [msgs, tools, subview]);

  // The composer and the dialog block resize the list's viewport: while
  // following, hold the bottom through those, not just deltas
  useEffect(() => {
    if (subview !== "chat") return;
    const el = listRef.current;
    if (!el || typeof ResizeObserver === "undefined") return;
    const ro = new ResizeObserver(() => {
      if (stickRef.current && posRef.current.mode === "tail")
        el.scrollTop = el.scrollHeight;
    });
    ro.observe(el);
    return () => ro.disconnect();
  }, [sid, subview]);

  // the phone can die without an unmount (an app kill): flush the
  // position on the last event that reliably fires on the way out
  useEffect(() => {
    const f = () => flushPersist();
    window.addEventListener("pagehide", f);
    return () => window.removeEventListener("pagehide", f);
  }, [flushPersist]);

  // ---- composer ---------------------------------------------------------
  const [text, setText] = useState("");
  useEffect(() => {
    if (composerPrefill !== null) {
      setText(composerPrefill);
      setComposerPrefill(null);
    }
  }, [composerPrefill]);

  // navigated to a different session: every state here is session-scoped
  // and must not survive the transition. `running` in particular gates
  // send() (steer vs prompt) — a stale true would steer a session with no
  // run in flight; the row/msgs reset avoids showing the previous
  // session's data during the fetch window
  useEffect(() => {
    setRow(null);
    setMsgs([]);
    setTools([]);
    setRunning(false);
    setSending(false);
    setDialogs([]);
    // an upload belongs to the session it was started in; the rows go with it
    setJobs([]);
    setPending([]);
    // the model state is session-scoped too: a leftover catalog would label
    // — and then switch — the wrong session. busy is session-scoped as well:
    // an in-flight switch belongs to the session we left, and a hung one must
    // not lock the next session's picker for the tab's life
    setCatalog(null);
    setMsgModel(null);
    setPicking(false);
    setModelErr(null);
    setModelBusy(false);
    // the refs key job state by id and would otherwise pin the last
    // session's File handles (and their tasks) for the tab's life: an
    // in-flight pump keeps its own file closure, and a half-finished
    // upload is re-offered from its staged record on the next visit
    jobFiles.current = {};
    jobTasks.current = {};
    setBanner(null);
    setText("");
    setClosing(false);
    setComposerPrefill(null);
    setFileEv(null);
    // the scroll position is per-session: a stale pin from the previous
    // session must not be applied to the new transcript
    stickRef.current = true;
    posRef.current = { mode: "tail" };
    savedPosRef.current = { mode: "tail" };
    restoreRef.current = null;
    landedRef.current = false;
    realSidRef.current = null;
    forceTailRef.current = false;
    glidingRef.current = false;
    // a pending persist from the previous session would stamp a key the
    // new one never queued; its position is already on disk (the attach
    // cleanup flushed it before this reset ran)
    if (persistTimer.current !== null) {
      window.clearTimeout(persistTimer.current);
      persistTimer.current = null;
    }
    setAtBottom(true);
  }, [sid]);

  async function send(mode: "auto" | "followup") {
    if (!sid || sending || !text.trim()) return;
    const t = text.trim();
    setSending(true);
    setText("");
    try {
      if (mode === "followup") {
        const r = await api.followUp(sid, t);
        if (r.disposition !== "handled") setRunning(true);
      } else if (runningRef.current) {
        // send while a run is active = steer
        const r = await api.steer(sid, t);
        if (r.disposition !== "handled") setRunning(true);
      } else {
        const r = await api.prompt(sid, t);
        if (r.disposition !== "handled") setRunning(true);
      }
      // the human just spoke — land at the latest and follow the answer
      posRef.current = { mode: "tail" };
      stickRef.current = true;
      setAtBottom(true);
      // snapshot not landed yet: its restore would otherwise apply the
      // previous visit's pin on top of this send — force the latest
      if (idRef.current === sid && realSidRef.current !== sid)
        forceTailRef.current = true;
      flushPersist();
      const el = listRef.current;
      if (el) el.scrollTop = el.scrollHeight;
      setBanner(null);
    } catch (e) {
      // navigated away: the session switch already reset this composer —
      // do not stamp the old session's failure on the new one
      if (idRef.current !== sid) return;
      // a failed send (network, 409 no live process, 502) must not eat the
      // message: restore it so a retry is a tap, not a retype
      setText(t);
      setBanner(String(e));
    } finally {
      setSending(false);
    }
  }

  async function onAbort() {
    if (!sid) return;
    try {
      await api.abort(sid);
    } catch (e) {
      setBanner(String(e));
    }
  }

  // ---- close (with confirm; abort first when a run is active) ----------
  async function closeSession() {
    if (!sid) return;
    setClosing(true);
    try {
      if (runningRef.current) {
        await api.abort(sid);
        // wait for the settle (bounded) before releasing
        for (let i = 0; i < 40 && runningRef.current; i++) {
          await new Promise((r) => setTimeout(r, 500));
        }
      }
      await api.releaseSession(sid);
      nav("/");
    } catch (e) {
      setBanner(String(e));
      setClosing(false);
    }
  }

  function runJob(id: string, file: File, resume?: api.StagedRecord) {
    const patch = (p: Partial<(typeof jobs)[number]>) =>
      setJobs((cur) => cur.map((j) => (j.id === id ? { ...j, ...p } : j)));
    const go = resume
      ? api.resumeStaged(sid!, resume, file, progress, task)
      : api.uploadResumable(sid!, file, progress, task, api.relName(file));
    function progress(sent: number, total: number) {
      patch({ sent, total });
    }
    function task(task: api.UploadTask) {
      // the registration is async (the POST /staged round-trip): a session
      // switch in the window has already cleared the table this id belonged
      // to, and writing into the new one would register a dead job
      if (idRef.current !== sid) return;
      jobTasks.current[id] = task;
    }
    go.then(
      () => patch({ status: "done", sent: file.size }),
      (e) => {
        const cancelled = e instanceof api.UploadCancelled;
        if (e instanceof api.StagedGone) {
          // the server's upload id is dead: the next retry must open a fresh
          // staged upload (retryJob reads this table), not resume the ghost
          delete jobTasks.current[id];
        }
        patch({
          status: cancelled ? "cancelled" : "failed",
          error: cancelled ? undefined : String((e as Error).message ?? e),
        });
        // a cancelled upload's record follows the server's drop (cancelStaged
        // forgets it only once the DELETE is confirmed): if the drop failed,
        // the bytes are still on the server and the next visit re-offers the
        // resume instead of re-sending the file
      },
    );
  }

  function sendFiles(files: File[]) {
    if (!sid || files.length === 0) return;
    for (const f of files) {
      // the upload name is the file's path within its pick: a folder pick
      // (webkitdirectory) arrives as the tree the human organized, a single
      // file as its name
      const name = api.relName(f);
      // two files with the same name are two rows, so the key cannot be a name
      const id = `${name}:${f.size}:${Math.random().toString(36).slice(2, 8)}`;
      jobFiles.current[id] = f;
      setJobs((cur) => [
        ...cur,
        { id, name, total: f.size, sent: 0, status: "uploading" },
      ]);
      runJob(id, f);
    }
  }

  function onFiles(files: FileList | null) {
    if (!files) return;
    sendFiles(Array.from(files));
  }

  function retryJob(id: string) {
    const f = jobFiles.current[id];
    if (!f) return;
    // the pump registered the server's upload id for this job: a retry must
    // resume from where the server actually is, not open a fresh upload and
    // orphan the bytes that already landed. A StagedGone failure clears the
    // registration (above), so a dead id falls through to a fresh start.
    const t = jobTasks.current[id];
    const resume = t
      ? { upload_id: t.uploadId, name: api.relName(f), total: f.size }
      : undefined;
    setJobs((cur) => cur.map((j) => (j.id === id ? { ...j, status: "uploading", error: undefined } : j)));
    runJob(id, f, resume);
  }

  // A half-finished upload from before this page load. The bytes the server
  // holds are not wasted — re-pick the same file (same name, same size) and
  // the rest goes; a different file is refused rather than spliced on.
  useEffect(() => {
    if (!sid) return;
    void (async () => {
      const local = api.localStaged(sid);
      if (local.length === 0) {
        setPending([]);
        return;
      }
      try {
        const held = new Set((await api.listStaged(sid)).staged.map((r) => r.upload_id));
        setPending(local.filter((r) => held.has(r.upload_id)));
      } catch {
        /* offline or gone: nothing to offer */
      }
    })();
  }, [sid]);

  function resumePending(rec: api.StagedRecord, file: File) {
    const id = `resume:${rec.upload_id}`;
    jobFiles.current[id] = file;
    setJobs((cur) => [
      ...cur,
      { id, name: rec.name, total: rec.total, sent: 0, status: "uploading" },
    ]);
    setPending((cur) => cur.filter((r) => r.upload_id !== rec.upload_id));
    runJob(id, file, rec);
  }

  async function discardPending(rec: api.StagedRecord) {
    const ok = await api.cancelStaged(sid!, rec.upload_id);
    if (ok) {
      setPending((cur) => cur.filter((r) => r.upload_id !== rec.upload_id));
    } else {
      // the drop did not land: the bytes are still on the server — say so
      // and keep the row, where the resume offer stays honest
      setBanner("could not drop the upload — it is still on the server and will expire");
    }
  }

  // paste a screenshot or a copied file straight into the session (the
  // composer keeps focus; a paste with no files is left alone)
  useEffect(() => {
    const onPaste = (e: ClipboardEvent) => {
      const files = e.clipboardData?.files;
      if (!files || files.length === 0) return;
      e.preventDefault();
      sendFiles(Array.from(files));
    };
    window.addEventListener("paste", onPaste);
    return () => window.removeEventListener("paste", onPaste);
    // sendFiles is re-created per render; re-binding it every render would
    // re-attach the listener for no reason (sid is the only real dependency)
  }, [sid]); // eslint-disable-line react-hooks/exhaustive-deps

  // dragend fires wherever the drop lands (or the drag is cancelled) — the
  // composer's own onDragLeave does not fire when a drag dies outside the
  // window, so without this the "drop to upload" hint lingers
  useEffect(() => {
    const onDragEnd = () => setDropping(false);
    window.addEventListener("dragend", onDragEnd);
    return () => window.removeEventListener("dragend", onDragEnd);
  }, []);

  // "edit + go from here" (user message context menu): fork the
  // conversation back to this user message, prefill the composer, and
  // re-attach for the new branch.
  async function editAt(m: Msg) {
    if (!sid) return;
    try {
      const r = await api.fork(sid, m.id);
      if (r.cancelled) {
        // the extension canceled the fork: the process is still on the
        // original branch — nothing to re-attach to
        setBanner("Fork was canceled — the conversation is unchanged");
        return;
      }
      setComposerPrefill(m.text);
      setBanner(null);
      // a fork swaps the branch: the old pin points into a transcript
      // that is half gone. forceTail also catches scrolls captured in the
      // re-attach window — they point at the old branch
      posRef.current = { mode: "tail" };
      stickRef.current = true;
      setAtBottom(true);
      forceTailRef.current = true;
      flushPersist();
      // the fork switches the process to a new session file: re-attach
      // for the fresh transcript (delayed: the file swap is not instant)
      if (forkTimer.current !== null) window.clearTimeout(forkTimer.current);
      forkTimer.current = window.setTimeout(() => {
        forkTimer.current = null;
        if (idRef.current === sid) void attach();
      }, 500);
    } catch (e) {
      setBanner(String(e));
    }
  }

  // "back to the latest": re-arm the follow and glide down. The glide's
  // own scroll events are swallowed by the glide guard — persisting a
  // mid-glide position would land the next visit mid-list
  function jumpToBottom() {
    posRef.current = { mode: "tail" };
    stickRef.current = true;
    setAtBottom(true);
    flushPersist();
    const el = listRef.current;
    if (!el) return;
    if (el.scrollTop + el.clientHeight + 1 >= el.scrollHeight)
      return; // already at the latest: no glide, no guard to leak
    glidingRef.current = true;
    glideLastY.current = el.scrollTop;
    el.scrollTo({ top: el.scrollHeight, behavior: "smooth" });
  }

  // What the human's own scroll means: within NEAR_BOTTOM of the latest =
  // "keep following"; further up = "I am reading — remember this spot"
  function onScroll() {
    const el = listRef.current;
    const ms = msgsRef.current;
    if (!el) return;
    const dist = el.scrollHeight - el.scrollTop - el.clientHeight;
    const bottom = dist <= NEAR_BOTTOM;
    if (glidingRef.current) {
      // the animation's own events move toward the bottom (scrollTop
      // non-decreasing): a backward move is the human cutting the glide
      // off, reaching the bottom is arrival — either way this event is
      // the human's: end the guard and process it as reading. A silent
      // gap does not end the guard (see glidingRef)
      const y = el.scrollTop;
      const cut = y < glideLastY.current;
      glideLastY.current = y;
      if (!cut && !bottom) return;
      glidingRef.current = false;
    }
    setAtBottom((b) => (b === bottom ? b : bottom));
    if (bottom) {
      stickRef.current = true;
      if (posRef.current.mode !== "tail") {
        posRef.current = { mode: "tail" };
        queuePersist();
      }
      return;
    }
    stickRef.current = false;
    if (ms.length === 0) return;
    // the anchor: the first message still straddling the top of the
    // viewport (the one being read) and how far into it the top edge
    // sits — that pair is what a re-attach matches on
    const kids = el.children;
    const st = el.scrollTop;
    // child bottom edges are monotonic (flex column, fixed gap): binary
    // search keeps the per-scroll-frame DOM reads to O(log n)
    let lo = 0;
    let hi = kids.length;
    while (lo < hi) {
      const mid = (lo + hi) >> 1;
      const kid = kids[mid] as HTMLElement;
      if (kid.offsetTop + kid.offsetHeight > st + 8) hi = mid;
      else lo = mid + 1;
    }
    const idx = lo === kids.length ? kids.length - 1 : lo;
    if (idx >= ms.length) return; // DOM/msgs mid-update mismatch: keep the last anchor
    const m = ms[idx];
    if (!m) return;
    const c = savedPosRef.current;
    const p: ScrollPos = {
      mode: "pin",
      fp: anchorFp(m),
      index: idx,
      // may be negative: the top edge can sit in the gap above the anchor
      // (or the list's top padding) — clamping would land the restore low
      offsetPx: st - (kids[idx] as HTMLElement).offsetTop,
    };
    posRef.current = p;
    // persist when the position moved meaningfully from what is on DISK
    // (the in-memory copy is always current)
    if (
      c.mode !== "pin" ||
      c.index !== p.index ||
      c.fp !== p.fp ||
      Math.abs(c.offsetPx - p.offsetPx) > 32
    )
      queuePersist();
  }

  if (!sid) return null;
  const showThinking = settings.show_thinking;
  // the last user message is the current position — forking from it is a
  // no-op, so its context menu offers no "edit + go from here"
  const lastUserId = [...msgs].reverse().find((m) => m.role === "user")?.id;
  const lastAssistant = [...msgs].reverse().find((m) => m.role === "assistant");
  void lastAssistant;

  return (
    <div className="page chat">
      <header className="topbar">
        <Link to="/" className="back" aria-label="back">
          ←
        </Link>
        <div className="title">
          <span className="name">{row?.display_name || sid.slice(0, 8)}</span>
          {row?.strict && (
            <span className="chip stable" title="strict session: read-only tools, no web">
              🔒
            </span>
          )}
          {row?.browser && (
            <button
              className={`chip browser ${row.browser_handoff ? "handoff" : ""}`}
              title={
                row.browser_handoff
                  ? `the agent asked for a human: ${row.browser_handoff}`
                  : "this session's own browser"
              }
              onClick={() => setSubview("browser")}
            >
              🌐{row.browser_handoff ? " ⚠" : ""}
            </button>
          )}
          <span className={`chip ${running ? "live" : "idle"}`}>
            {running ? "running" : row?.live_process ? "idle" : "offline"}
          </span>
          {catalog && catalog.models.length > 1 ? (
            <button
              className="chip model"
              title="this session's model — tap to switch"
              onClick={() => {
                setModelErr(null);
                setPicking(true);
              }}
            >
              {modelLabel(model)}
            </button>
          ) : (
            // one model declared (or the catalog not loaded yet): nothing
            // to choose, so this labels rather than opens
            <span
              className="chip model"
              title={catalog ? "this config declares one model" : "this session's model"}
            >
              {modelLabel(model)}
            </span>
          )}
        </div>
        <div className="actions">
          <button
            className={`btn ${row?.stable ? "primary" : "ghost"}`}
            onClick={async () => {
              try {
                await api.setStable(sid, !row?.stable);
                await refreshRow(sid);
              } catch (e) {
                setBanner(String(e));
              }
            }}
          >
            {row?.stable ? "📌 pinned" : "pin"}
          </button>
          <button
            className="btn ghost"
            onClick={() => {
              const s = window.confirm(
                running
                  ? "Close this session? A run is active — it will be aborted first, then the session released."
                  : "Close this session? It will be released: its files and transcript are deleted.",
              );
              if (s) void closeSession();
            }}
            disabled={closing}
          >
            {closing ? "closing…" : "close"}
          </button>
        </div>
      </header>

      <nav className="tabs">
        {(row?.browser
          ? (["chat", "files", "browser"] as const)
          : (["chat", "files"] as const)
        ).map((t) => (
          <button
            key={t}
            className={`tab ${subview === t ? "on" : ""}`}
            onClick={() => setSubview(t)}
          >
            {t}
          </button>
        ))}
      </nav>

      {banner && <div className="banner err">{banner}</div>}

      {subview === "chat" && (
        <>
          <div className="chat-body">
            <div className="messages" ref={listRef} onScroll={onScroll}>
              {msgs.map((m, i) => {
                const tool =
                  m.role === "assistant"
                    ? tools.filter((t) =>
                        m.tool_calls.some((tc) => tc.id === t.toolCallId),
                      )
                    : [];
                return (
                  <Message
                    key={m.id}
                    m={m}
                    showThinking={showThinking}
                    tools={tool}
                    streaming={
                      i === msgs.length - 1 && m.role === "assistant" && running
                    }
                    onEdit={
                      m.role === "user" && m.text !== "" && m.id !== lastUserId
                        ? editAt
                        : undefined
                    }
                  />
                );
              })}
              {msgs.length === 0 && !running && (
                <div className="empty">No messages yet — start below.</div>
              )}
            </div>
            {!atBottom && (
              <button className="jump" onClick={jumpToBottom}>
                ↓ latest
              </button>
            )}
          </div>

          {/* pending extension dialogs: the run waits on the human here */}
          <Dialogs
            sid={sid}
            dialogs={dialogs}
            onChanged={() => void refreshDialogs()}
          />

          <div
            className={`composer${dropping ? " dropping" : ""}`}
            onDragOver={(e) => {
              e.preventDefault();
              setDropping(true);
            }}
            onDragLeave={() => setDropping(false)}
            onDrop={(e) => {
              e.preventDefault();
              setDropping(false);
              sendFiles(Array.from(e.dataTransfer?.files ?? []));
            }}
          >
            {dropping && <div className="drop-hint">drop to upload</div>}
            {jobs.length > 0 && (
              <div className="uploads">
                {jobs.map((j) => (
                  <div key={j.id} className={`up ${j.status}`}>
                    <span className="up-name" title={j.name}>
                      {j.name}
                    </span>
                    {j.status === "uploading" && (
                      <>
                        <span className="bar" aria-label="uploaded so far">
                          <span
                            className="fill"
                            style={{
                              width: `${Math.round((j.sent / Math.max(j.total, 1)) * 100)}%`,
                            }}
                          />
                        </span>
                        <span className="muted sm">
                          {fmtBytes(j.sent)} / {fmtBytes(j.total)}
                        </span>
                        <button
                          className="btn ghost xs"
                          onClick={() => jobTasks.current[j.id]?.cancel()}
                        >
                          cancel
                        </button>
                      </>
                    )}
                    {j.status === "done" && <span className="muted sm">✓ uploaded</span>}
                    {j.status === "cancelled" && (
                      <span className="muted sm">cancelled — nothing was delivered</span>
                    )}
                    {j.status === "failed" && (
                      <>
                        <span className="muted sm" title={j.error}>
                          stopped at {fmtBytes(j.sent)} — {j.error}
                        </span>
                        <button className="btn xs" onClick={() => retryJob(j.id)}>
                          resume
                        </button>
                      </>
                    )}
                  </div>
                ))}
              </div>
            )}
            {pending.length > 0 && (
              <div className="uploads pending">
                {pending.map((r) => (
                  <div key={r.upload_id} className="up pending">
                    <span className="up-name" title={r.name}>
                      unfinished: {r.name} ({fmtBytes(r.total)})
                    </span>
                    <label className="mini">
                      <input
                        type="file"
                        style={{ display: "none" }}
                        onChange={(e) => {
                          const f = e.target.files?.[0];
                          if (f) resumePending(r, f);
                          e.target.value = "";
                        }}
                      />
                      <span className="btn xs">pick the same file to finish</span>
                    </label>
                    <button className="btn ghost xs" onClick={() => void discardPending(r)}>
                      discard
                    </button>
                  </div>
                ))}
              </div>
            )}
            <div className="row settings-row">
              <label className="mini">
                <input
                  type="checkbox"
                  checked={settings.show_thinking}
                  onChange={(e) => {
                    const n = { ...settings, show_thinking: e.target.checked };
                    try {
                      localStorage.setItem("servitor.settings", JSON.stringify(n));
                    } catch { /* private mode */ }
                    setSettings(n);
                  }}
                />
                thinking
              </label>
              <label className="mini">
                coalesce{" "}
                <select
                  value={settings.coalesce}
                  onChange={(e) => {
                    const n = { ...settings, coalesce: Number(e.target.value) };
                    try {
                      localStorage.setItem("servitor.settings", JSON.stringify(n));
                    } catch { /* private mode */ }
                    setSettings(n);
                  }}
                >
                  {[0, 50, 150, 300].map((v) => (
                    <option key={v} value={v}>
                      {v === 0 ? "off" : `${v}ms`}
                    </option>
                  ))}
                </select>
              </label>
              <label className="mini grow">
                <input
                  type="file"
                  multiple
                  style={{ display: "none" }}
                  onChange={(e) => {
                    onFiles(e.target.files);
                    e.target.value = "";
                  }}
                />
                <span
                  className="btn ghost sm"
                  onClick={() => {
                    const el = document.querySelector<HTMLInputElement>(
                      '.settings-row input[type="file"]:not([webkitdirectory])',
                    );
                    el?.click();
                  }}
                >
                  attach
                </span>
              </label>
              {/* a whole folder, the tree shape included: the pick's relative
                  paths are the upload names, so the inbox keeps the folders
                  (each file uploads independently and resumes independently) */}
              <label className="mini">
                <input
                  type="file"
                  style={{ display: "none" }}
                  {...({ webkitdirectory: "", directory: "" } as Record<string, string>)}
                  onChange={(e) => {
                    onFiles(e.target.files);
                    e.target.value = "";
                  }}
                />
                <span
                  className="btn ghost sm"
                  onClick={() => {
                    const el = document.querySelector<HTMLInputElement>(
                      '.settings-row input[webkitdirectory]',
                    );
                    el?.click();
                  }}
                >
                  folder
                </span>
              </label>
            </div>
            <div className="row send-row">
              <textarea
                className="input"
                rows={2}
                disabled={sending}
                placeholder={
                  running ? "steer the run…" : "message… (send = steer while running)"
                }
                value={text}
                onChange={(e) => setText(e.target.value)}
                onKeyDown={(e) => {
                  if (e.key === "Enter" && !e.shiftKey) {
                    e.preventDefault();
                    void send("auto");
                  }
                }}
              />
              <div className="send-btns">
                <button
                  className="btn ghost"
                  onClick={() => void send("followup")}
                  disabled={!running || sending || !text.trim()}
                  title="queue a follow-up turn in the current run"
                >
                  follow-up
                </button>
                <button
                  className="btn primary"
                  onClick={() => void send("auto")}
                  disabled={sending || !text.trim()}
                >
                  {running ? "steer" : "send"}
                </button>
              </div>
            </div>
            {/* always-visible abort while a run is active */}
            {running && (
              <button className="btn danger wide" onClick={() => void onAbort()}>
                ■ abort
              </button>
            )}
          </div>

          {/* the agent's tab, below the message bar: big enough to watch while
              the run streams and the human types — one tap for the real
              screen. It renders nothing until this viewer turns frames on
              (the "live frames" toggle on the browser tab); the 🌐 chip in
              the header is the way in either way. A strict or plain session
              has no browser to film, and a placeholder that opens an absent
              panel is worse than nothing */}
          {row?.browser && frames.enabled ? (
            <div className="frame-strip">
              <FrameThumb frames={frames} onOpen={() => setSubview("browser")} />
            </div>
          ) : null}
        </>
      )}

      {subview === "files" && (
        // keyed per session: /s/A → /s/B keeps this element mounted, and
        // everything in it (rows, kept/in-lib badges) is session-scoped —
        // the remount is the reset. It costs a 304, not a fetch: the
        // per-sid listings are module-cached, the badges are localStorage
        <Files
          key={sid}
          sid={sid}
          ev={fileEv}
          onAttached={(name) => {
            setText((cur) =>
              cur.trim().length === 0
                ? `I put ${name} in inbox/ — start from that.`
                : `${cur}\n\nI also put ${name} in inbox/.`,
            );
            setSubview("chat");
          }}
        />
      )}

      {subview === "browser" && (
        // mounted only while this tab is showing: leaving it unmounts the
        // panel, and the panel's cleanup closes the viewer websocket. A
        // browser nobody is looking at must not hold a pipe open.
        <BrowserPanel
          key={sid}
          sid={sid}
          tick={browserTick}
          handoff={row?.browser_handoff ?? null}
          frames={frames}
          onLinked={setScreenLinked}
          onClose={() => setSubview("chat")}
          onClearHandoff={async () => {
            try {
              await api.browserHandoff(sid, null);
              await refreshRow(sid);
            } catch (e) {
              setBanner(String(e));
            }
          }}
        />
      )}
      {picking && catalog && (
        <ModelPicker
          catalog={catalog}
          current={model}
          busy={modelBusy}
          error={modelErr}
          onPick={(m) => void pickModel(m)}
          onClose={() => {
            setPicking(false);
            setModelErr(null);
          }}
        />
      )}
    </div>
  );
}

function partialText(p: any): string | undefined {
  if (!p) return undefined;
  const c = p.content;
  if (Array.isArray(c))
    return c
      .filter((x: any) => x?.type === "text")
      .map((x: any) => x.text)
      .join("");
  return undefined;
}

function resultText(r: any): string {
  if (!r) return "";
  const c = r.content;
  if (typeof c === "string") return c;
  if (Array.isArray(c))
    return c
      .filter((x: any) => x?.type === "text")
      .map((x: any) => x.text)
      .join("");
  return "";
}

function mapMessage(entry: { id: string; message: any }): Msg | null {
  const m = entry.message ?? {};
  const role = m.role;
  if (role !== "assistant" && role !== "user" && role !== "toolResult") return null;
  const content = m.content;
  let text = "";
  let thinking = "";
  const tool_calls: ToolCall[] = [];
  if (typeof content === "string") text = content;
  else if (Array.isArray(content)) {
    for (const p of content) {
      if (!p) continue;
      if (p.type === "text") text += p.text ?? "";
      else if (p.type === "thinking") thinking += p.thinking ?? "";
      else if (p.type === "toolCall")
        tool_calls.push({ id: p.id ?? "", name: p.name ?? "", arguments: p.arguments ?? {} });
    }
  }
  return {
    id: entry.id,
    parent_id: null,
    timestamp: null,
    role: role === "toolResult" ? "tool_result" : role,
    text,
    thinking,
    thinking_signature: "",
    tool_calls,
  };
}
