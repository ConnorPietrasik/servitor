import { useEffect, useState } from "react";
import type { MouseEvent as RMouseEvent } from "react";
import type { Msg, ToolCall, ToolImage } from "../types";
import { charCount, fmtBytes } from "../format";
import { manifestFor } from "../blocks";
import Tail from "./Tail";
import { argsKey, resultKey } from "../panels";
import { isLiveSlot } from "../rows";

interface Props {
  m: Msg;
  // the parent owns every panel's open state: whether a panel is open
  // decides what the server sends for it, so the truth cannot live here.
  // Thinking is keyed per block — a message can interleave several
  // thinking parts, each with its own toggle
  thinkingOpen: (block: number) => boolean;
  onToggleThinking: (block: number, open: boolean) => void;
  toolOpen: (key: string) => boolean;
  onToggleTool: (key: string, open: boolean) => void;
  tools: { toolCallId: string; name: string; args: Record<string, unknown>; status: string; result?: string; durationMs?: number; result_chars?: number; result_omitted?: boolean; args_chars?: number; args_omitted?: boolean; images?: ToolImage[] }[];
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

  // pi's part order, when the manifest covers the bodies; otherwise the
  // fixed order below (blocks.ts)
  const manifest = manifestFor(m);

  const renderTool = (tc: ToolCall, key: string) => (
    <ToolLine
      key={key}
      tc={tc}
      live={tools.find((t) => t.toolCallId === tc.id)}
      streaming={streaming}
      open={toolOpen(argsKey(tc.id, tc.name))}
      onOpen={(o) => onToggleTool(argsKey(tc.id, tc.name), o)}
      fetchable={!!tc.id}
    />
  );
  // one thinking panel: its own toggle (keyed by the thinking-block
  // ordinal), its slice of the accumulator when it streamed, `size` (its
  // own manifest chars, or the message total on the fallback path)
  // when the projection withheld it, and whether its body is still
  // growing (follow the tail: the panel must not make the human scroll)
  const renderThinking = (
    key: string,
    block: number,
    body: string,
    size: number,
    follow: boolean,
  ) => {
    const omitted = !!m.thinking_omitted;
    if (!body && !omitted) return null; // an empty part carries nothing
    const chars = size;
    return (
      <div key={key} className="thinking">
        <button
          className="mini-btn"
          onClick={() => onToggleThinking(block, !thinkingOpen(block))}
        >
          {thinkingOpen(block) ? "▾" : "▸"} thinking
          {!body && chars ? ` · ${chars} chars` : ""}
        </button>
        {thinkingOpen(block) &&
          (body ? (
            <Tail className="thinking-body" follow={follow}>
              {body}
            </Tail>
          ) : (
            <div className="muted sm thinking-body">
              {chars
                ? `${chars} chars — ${withheldNote(
                    streaming && isLiveSlot(m.id),
                    !isLiveSlot(m.id),
                  )}`
                : streaming
                  ? "arrives when the message completes"
                  : "loading thinking…"}
            </div>
          ))}
      </div>
    );
  };
  const renderText = (key: string, body: string, caret: boolean) =>
    body ? (
      <div
        key={key}
        className={`bubble ${m.role}`}
        onContextMenu={isUser ? openMenu : undefined}
      >
        <pre className="text">{body}</pre>
        {caret && streaming && <span className="caret" />}
      </div>
    ) : null;
  // the manifest walk: per-kind cumulative offsets slice each part out
  // of its accumulator; tool blocks take the tool call at their ordinal
  const renderBlocks = () => {
    let textAt = 0;
    let thinkAt = 0;
    let toolAt = 0;
    let thinkBlock = 0;
    // the caret rides the LAST text block while the message streams
    let caretAt = -1;
    manifest!.forEach((b, i) => {
      if (b.kind === "text") caretAt = i;
    });
    return manifest!.map((b, i) => {
      if (b.kind === "text") {
        const body = m.text.slice(textAt, textAt + b.chars);
        textAt += b.chars;
        return renderText(`tx-${i}`, body, i === caretAt);
      }
      if (b.kind === "thinking") {
        const body = m.thinking.slice(thinkAt, thinkAt + b.chars);
        thinkAt += b.chars;
        // only the LAST block can still be filling: a part after it has
        // started (so thinking closed) or the message ended
        const el = renderThinking(
          `th-${i}`,
          thinkBlock,
          body,
          b.chars,
          streaming && i === manifest!.length - 1,
        );
        thinkBlock++;
        return el;
      }
      const tc = m.tool_calls[toolAt];
      toolAt++;
      return tc ? renderTool(tc, `tl-${i}`) : null;
    });
  };
  return (
    <div className={`msg ${m.role}`}>
      {m.role === "tool_result" && (
        <ToolResult
          name={m.tool_name ?? "tool"}
          text={m.result ?? ""}
          chars={m.result_chars ?? (m.result_omitted ? -1 : undefined)}
          images={m.images}
          is_error={!!m.is_error}
          streaming={streaming}
          fetchable={!!m.tool_call_id}
          open={toolOpen(resultKey(m.tool_call_id ?? "", m.id))}
          onOpen={(o) => onToggleTool(resultKey(m.tool_call_id ?? "", m.id), o)}
        />
      )}
      {manifest ? (
        <div className="blocks">{renderBlocks()}</div>
      ) : (
        <>
          {m.role === "assistant" && m.tool_calls.length > 0 && (
            <div className="tool-lines">
              {m.tool_calls.map((tc, i) =>
                renderTool(tc, tc.id || `${tc.name}:${i}`),
              )}
            </div>
          )}
          {m.role === "assistant" &&
            renderThinking("th", 0, m.thinking, m.thinking_chars ?? 0, streaming)}
          {(m.role === "user" || m.role === "assistant") &&
            renderText("bubble", m.text, true)}
        </>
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
  fetchable,
}: {
  tc: ToolCall;
  live?: {
    status: string;
    result?: string;
    durationMs?: number;
    args_chars?: number;
    args_omitted?: boolean;
    images?: ToolImage[];
  };
  streaming: boolean;
  open: boolean;
  onOpen: (open: boolean) => void;
  // whether a panel on this body can ever be fetched (see withheldNote)
  fetchable: boolean;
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
      {/* args arrive whole with the call: they open at the top, where the
          command starts. A call with no finished body yet says so rather
          than claiming the call took no arguments */}
      {open && (
        <Tail className="tool-args">
          {shown ||
            (live?.status === "running"
              ? "in progress…"
              : argsOmitted
                ? `args (${argChars} chars) — ${withheldNote(streaming, fetchable)}`
                : "(no args)")}
        </Tail>
      )}
      {/* the one body that grows while the row is on screen: the running
          tool's output, streamed a chunk per tick */}
      {live?.status === "running" && live.result ? (
        <Tail className="tool-partial" follow>
          {live.result}
        </Tail>
      ) : null}
      {open && live?.images?.length ? <ToolImages imgs={live.images} /> : null}
    </div>
  );
}

function ToolResult({
  name,
  text,
  chars,
  images,
  is_error,
  streaming,
  fetchable,
  open,
  onOpen,
}: {
  name: string;
  text: string;
  // the size of a result this subscriber never received (undefined: the
  // body is here, or was empty; -1: omitted, size unknown)
  chars?: number;
  images?: ToolImage[];
  is_error: boolean;
  streaming: boolean;
  open: boolean;
  onOpen: (open: boolean) => void;
  // whether a panel on this body can ever be fetched (see withheldNote)
  fetchable: boolean;
}) {
  const absent = !text && chars !== undefined;
  const size = chars && chars > 0 ? chars : charCount(text);
  const img = imgNote(images);
  // the label is the text body's size and the picture meter — both known
  // whether or not the bytes rode, so the row reads the same lean and
  // verbose (only the panel changes). An image-only output has no text body
  // to size: the meter is the whole story.
  const body = absent ? `${size} chars (not streamed)` : `${charCount(text)} chars`;
  const label = is_error
    ? "error"
    : [size === 0 ? "" : body, img].filter(Boolean).join(" · ") || "no output";
  return (
    <div className={`tool-result ${is_error ? "err" : ""}`}>
      <button className="mini-btn" onClick={() => onOpen(!open)}>
        {open ? "▾" : "▸"} {name}: {label}
      </button>
      {open && (
        <>
          {images && images.length > 0 && <ToolImages imgs={images} />}
          {/* an image-only output has no text body: the panel is the
              pictures, not an empty box under them. A settled output
              opens at the top and follows only if the human scrolled it
              to the tail */}
          {(text || absent) && (
            <Tail className="tool-body">
              {text}
              {absent && `${size} chars — ${withheldNote(streaming, fetchable)}`}
            </Tail>
          )}
        </>
      )}
      {!open && !absent && text.length > 0 && (
        <div className="muted sm">… (tap to expand {charCount(text)} chars)</div>
      )}
    </div>
  );
}

// the row's picture meter: how many images the output carries and what they
// weigh. The sizes are known whether or not the bytes rode, so the line
// reads the same lean and verbose — the panel is what changes.
function imgNote(imgs?: ToolImage[]): string {
  if (!imgs?.length) return "";
  const bytes = imgs.reduce((n, im) => n + (im.bytes || 0), 0);
  return `${imgs.length} img · ${fmtBytes(bytes)}`;
}

const imgSrc = (im: ToolImage) => `data:${im.mime};base64,${im.data ?? ""}`;

// a part renders only with an image mime: pi always sets one, but a part
// without a recognizable type gets the meter, not a broken thumbnail
const renderable = (im: ToolImage) => im.mime.startsWith("image/");

// what the agent looked at: the pictures a tool output carried. They render
// only in an open panel — the bytes ride the wire only for a subscriber that
// asked for tool bodies, and the expand is the re-attach that brings them
// (a row still holding only its meters is the in-flight window before it
// lands). A tap opens the picture full size: a phone cannot read a
// screenshot at thumbnail size.
function ToolImages({ imgs }: { imgs: ToolImage[] }) {
  const [zoom, setZoom] = useState<ToolImage | null>(null);
  useEffect(() => {
    if (!zoom) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") setZoom(null);
    };
    document.addEventListener("keydown", onKey);
    return () => document.removeEventListener("keydown", onKey);
  }, [zoom]);
  return (
    <>
      <div className="tool-imgs">
        {imgs.map((im, i) =>
          im.data && renderable(im) ? (
            <button
              key={i}
              className="btn tool-img"
              title={`${im.mime} · ${fmtBytes(im.bytes)} — tap for full size`}
              onClick={() => setZoom(im)}
            >
              <img src={imgSrc(im)} alt={`${im.mime} ${fmtBytes(im.bytes)}`} />
            </button>
          ) : (
            <div key={i} className="tool-img wait">
              {im.mime} · {fmtBytes(im.bytes)}
              {im.data ? " — not an image" : " — loading…"}
            </div>
          ),
        )}
      </div>
      {zoom && (
        <>
          <div className="ctx-overlay" onClick={() => setZoom(null)} />
          <div
            className="lightbox"
            role="dialog"
            aria-label={`${zoom.mime} ${fmtBytes(zoom.bytes)}`}
            onClick={() => setZoom(null)}
          >
            <img src={imgSrc(zoom)} alt="" />
          </div>
        </>
      )}
    </>
  );
}

// the body was withheld by the server: when does it arrive? Reasoning is
// bought by the row's entry id, which a snapshot is the only thing that
// hands a row this tab minted — so the question is whether the row is still
// being written. One that is: the body arrives when the message completes.
// One that is not: the read this panel's own tap spends can name it.
//
// `fetchable`: a body is bought by the call, the message, or nothing at all
// — a tool panel with no call to name is never fetched and must not say it
// is loading.
const withheldNote = (streaming: boolean, fetchable: boolean) =>
  streaming
    ? "arrives when the message completes"
    : fetchable
      ? "not streamed to a collapsed panel; loading them now…"
      : "not streamed to a collapsed panel";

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
