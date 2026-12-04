import { useEffect, useState } from "react";
import type { MouseEvent as RMouseEvent } from "react";
import type { Msg, ToolCall } from "../types";
import { charCount } from "../format";

interface Props {
  m: Msg;
  // the parent owns every panel's open state: whether a panel is open
  // decides what the server sends for it, so the truth cannot live here
  thinkingOpen: boolean;
  onToggleThinking: (open: boolean) => void;
  toolOpen: (key: string) => boolean;
  onToggleTool: (key: string, open: boolean) => void;
  tools: { toolCallId: string; name: string; args: Record<string, unknown>; status: string; result?: string; durationMs?: number; result_chars?: number; result_omitted?: boolean; args_chars?: number; args_omitted?: boolean }[];
  streaming: boolean;
  // "edit + go from here" — set only for older user messages (the last
  // one is the current position; forking from it is a no-op)
  onEdit?: (m: Msg) => void;
}

// one message bubble: bodies are whatever the wire delivered (a
// withheld body shows only its size). User bubbles carry a context
// menu (right-click / long-press): copy, and fork from here.
export default function Message({
  m,
  thinkingOpen,
  onToggleThinking,
  toolOpen,
  onToggleTool,
  tools,
  streaming,
  onEdit,
}: Props) {
  const [menu, setMenu] = useState<{ x: number; y: number } | null>(null);

  // Escape closes the context menu
  useEffect(() => {
    if (!menu) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") setMenu(null);
    };
    document.addEventListener("keydown", onKey);
    return () => document.removeEventListener("keydown", onKey);
  }, [menu]);

  function openMenu(e: RMouseEvent<HTMLDivElement>) {
    e.preventDefault(); // suppress the browser's own (text-select) menu
    setMenu({
      x: Math.max(4, Math.min(e.clientX, window.innerWidth - 200)),
      y: Math.min(Math.max(e.clientY, 4), window.innerHeight - 110),
    });
  }

  async function copyText() {
    setMenu(null);
    try {
      await navigator.clipboard.writeText(m.text);
    } catch {
      /* clipboard unavailable or permission denied */
    }
  }

  const isUser = m.role === "user";
  // body withheld by the server: the marker says one existed
  const thinkingAbsent = !m.thinking && !!m.thinking_omitted;
  return (
    <div className={`msg ${m.role}`}>
      {m.role === "assistant" && m.tool_calls.length > 0 && (
        <div className="tool-lines">
          {m.tool_calls.map((tc) => (
            <ToolLine
              key={tc.id || tc.name}
              tc={tc}
              live={tools.find((t) => t.toolCallId === tc.id)}
              streaming={streaming}
              // namespaced keys ("t:" / "r:"): the args panel and the
              // result panel are separate panels on different rows —
              // sharing the bare tool id would open both at once
              open={toolOpen(`t:${tc.id || tc.name}`)}
              onOpen={(o) => onToggleTool(`t:${tc.id || tc.name}`, o)}
            />
          ))}
        </div>
      )}
      {m.role === "tool_result" && (
        <ToolResult
          name={m.tool_name ?? "tool"}
          text={m.result ?? ""}
          chars={m.result_chars ?? (m.result_omitted ? -1 : undefined)}
          is_error={!!m.is_error}
          streaming={streaming}
          open={toolOpen(`r:${m.tool_call_id || m.id}`)}
          onOpen={(o) => onToggleTool(`r:${m.tool_call_id || m.id}`, o)}
        />
      )}
      {m.role === "assistant" && (m.thinking || thinkingAbsent) && (
        <div className="thinking">
          <button className="mini-btn" onClick={() => onToggleThinking(!thinkingOpen)}>
            {thinkingOpen ? "▾" : "▸"} thinking
            {thinkingAbsent && m.thinking_chars
              ? ` · ${m.thinking_chars} chars`
              : ""}
          </button>
          {thinkingOpen &&
            (m.thinking ? (
              <pre className="thinking-body">{m.thinking}</pre>
            ) : (
              <div className="muted sm thinking-body">
                {m.thinking_chars
                  ? `${m.thinking_chars} chars — ${withheldNote(streaming)}`
                  : streaming
                    ? "arrives when the message completes"
                    : "loading thinking…"}
              </div>
            ))}
        </div>
      )}
      {(m.role === "user" || (m.role === "assistant" && m.text)) && (
        <div
          className={`bubble ${m.role}`}
          onContextMenu={isUser ? openMenu : undefined}
        >
          <pre className="text">{m.text}</pre>
          {streaming && <span className="caret" />}
        </div>
      )}
      {menu && (
        <>
          <div className="ctx-overlay" onClick={() => setMenu(null)} />
          <div
            className="ctxmenu"
            style={{ left: menu.x, top: menu.y }}
            role="menu"
          >
            <button role="menuitem" onClick={() => void copyText()}>
              copy
            </button>
            {onEdit && (
              <button
                role="menuitem"
                onClick={() => {
                  setMenu(null);
                  onEdit(m);
                }}
              >
                edit + go from here
              </button>
            )}
          </div>
        </>
      )}
      {m.role === "assistant" && m.model && (
        <div className="meta">
          {m.model}
          {m.usage && typeof m.usage.totalTokens === "number" ? ` · ${(m.usage as any).totalTokens} tok` : ""}
        </div>
      )}
    </div>
  );
}

function ToolLine({
  tc,
  live,
  streaming,
  open,
  onOpen,
}: {
  tc: ToolCall;
  live?: {
    status: string;
    result?: string;
    durationMs?: number;
    args_chars?: number;
    args_omitted?: boolean;
  };
  streaming: boolean;
  open: boolean;
  onOpen: (open: boolean) => void;
}) {
  const argsOmitted = !!(tc.arguments_omitted ?? live?.args_omitted);
  const argChars = tc.arguments_chars ?? live?.args_chars ?? 0;
  const args = Object.entries(tc.arguments ?? {})
    .filter(([k]) => k !== "_raw")
    .map(([k, v]) => `${k}=${typeof v === "string" ? v : JSON.stringify(v)}`)
    .join(" ");
  const raw = (tc.arguments as any)._raw;
  const shown = args || (typeof raw === "string" ? raw : "");
  const status = live?.status ?? "done";
  return (
    <div className="tool-line">
      <button className="mini-btn" onClick={() => onOpen(!open)}>
        {open ? "▾" : "▸"} ⚙ {tc.name}{" "}
        <span className={`tst ${status}`}>
          {status === "running" ? "…" : status === "error" ? "!" : "✓"}
          {live?.durationMs != null ? ` ${Math.round(live.durationMs)}ms` : ""}
        </span>
      </button>
      {open && (
        <pre className="tool-args">
          {shown ||
            (argsOmitted
              ? `args (${argChars} chars) — ${withheldNote(
                  streaming && live?.status !== "running",
                )}`
              : "(no args)")}
        </pre>
      )}
      {live?.status === "running" && live.result ? (
        <pre className="tool-partial">{live.result}</pre>
      ) : null}
    </div>
  );
}

function ToolResult({
  name,
  text,
  chars,
  is_error,
  streaming,
  open,
  onOpen,
}: {
  name: string;
  text: string;
  // the size of a result this subscriber never received (undefined: the
  // body is here, or was empty; -1: omitted, size unknown)
  chars?: number;
  is_error: boolean;
  streaming: boolean;
  open: boolean;
  onOpen: (open: boolean) => void;
}) {
  const absent = !text && chars !== undefined;
  const size = chars && chars > 0 ? chars : charCount(text);
  return (
    <div className={`tool-result ${is_error ? "err" : ""}`}>
      <button className="mini-btn" onClick={() => onOpen(!open)}>
        {open ? "▾" : "▸"} {name}:{" "}
        {is_error
          ? "error"
          : absent
            ? `${size} chars (not streamed)`
            : `${charCount(text)} chars`}
      </button>
      {open && (
        <pre className="tool-body">
          {text}
          {absent && `${size} chars — ${withheldNote(streaming)}`}
        </pre>
      )}
      {!open && !absent && text.length > 0 && (
        <div className="muted sm">… (tap to expand {charCount(text)} chars)</div>
      )}
    </div>
  );
}

// the body was withheld by the server: when does it arrive? A settled
// message loads on the re-attach the expand triggers; the in-flight tail
// cannot ride that fetch — pi persists it on completion, so its body
// arrives when the message does (or live, if its block is still open)
const withheldNote = (streaming: boolean) =>
  streaming
    ? "arrives when the message completes"
    : "not streamed to a collapsed panel; loading them now…";

// a compaction marker row: the branch's position marker in the
// transcript. The summary is always hidden — no checkbox; the wire
// carries it only while this panel is open. A compaction is always
// settled (pi persists the entry before the event), so a withheld body
// loads on the re-attach the expand triggers
export function CompactionRow({
  m,
  open,
  onOpen,
}: {
  m: Msg;
  open: boolean;
  onOpen: (open: boolean) => void;
}) {
  const size = m.summary ? charCount(m.summary) : m.summary_chars;
  return (
    <div className="msg compaction">
      <button className="mini-btn" onClick={() => onOpen(!open)}>
        {open ? "▾" : "▸"} compaction
        {size ? ` · ${size} chars` : ""}
        {m.tokens_before
          ? ` · ~${m.tokens_before.toLocaleString()} tokens summarized`
          : ""}
      </button>
      {open &&
        (m.summary ? (
          <pre className="compaction-body">{m.summary}</pre>
        ) : (
          <div className="muted sm compaction-body">
            {size ? `${size} chars — loading them now…` : "loading summary…"}
          </div>
        ))}
    </div>
  );
}
