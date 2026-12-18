// The rows a tool output becomes, and the shapes it arrives in.
//
// A tool's bytes reach the UI two ways: as a stream frame while the tool
// runs and as a transcript entry once it is persisted. The row built here is
// the SECOND shape, and it must come out field for field the same as the
// first (test/rows.test.ts): the row a run leaves on screen is the row a
// re-attach or a reload shows.
//
// What does NOT arrive live is the body. The "expanded by default" box is
// what puts tool content on the wire; without it the row carries the call's
// name and the size of an output it has not been sent, and opening the panel
// is what fetches it (see panels.ts).

import type { Msg, Row, ToolImage } from "./types";

// ---- row identity ---------------------------------------------------- #
// The key a row renders under, and the two moments a row is re-identified.
// Re-keying a row remounts it: its open panels' DOM, its scroll, and any
// thumbnail already decoded all go with it.

// A tool result's identity is the call it answers — the live row and the
// snapshot's copy of the same entry agree on it, and neither carries the
// other's id yet. Everything else is keyed by what it is.
export function rowKey(m: Row): string {
  if (m.role === "tool_result" && m.tool_call_id) return `tr:${m.tool_call_id}`;
  return m.uid ?? m.id;
}

// Every id this UI mints itself carries the one prefix, and every mint
// site builds its id from these constants: the difference between a minted
// id and a transcript one is load-bearing on the wire (a `think:` ask names
// a message by its entry id, and a minted id names nothing), so a prefix
// spelled out at a mint site and then drifting would put an ask on the wire
// that matches no row and reads as content that is never coming.
export const LIVE_PREFIX = "live-";
// Did THIS client mint the id, or did the transcript? A minted row has no
// entry id, so there is nothing to name on the wire — panels.ts's
// `thinkWants` asks NOTHING for one, and the branch read a panel's own tap
// spends is what gets the body.
export const isLiveId = (id: string) => id.startsWith(LIVE_PREFIX);
// Is the id an in-flight ASSISTANT SLOT specifically? Narrower than
// isLiveId on purpose: a row a `message_end` just settled keeps a minted
// `end-` id, and appending a delta to it would write into a completed
// message.
export const LIVE_SLOT = `${LIVE_PREFIX}a-`;
export const isLiveSlot = (id: string) => id.startsWith(LIVE_SLOT);
// A live row that is no longer being written: this tab saw its
// `message_end`, so the message is complete here while pi is still a moment
// from appending the entry — and that entry's id is the only thing
// `think:<id>` can ask by, so these are the rows one branch read away from
// having a body (panels.ts's `unnamedReasoning`). Only an assistant row is
// ever asked this: the other minted ids name rows with no reasoning.
export const isSettledLiveId = (id: string) => isLiveId(id) && !isLiveSlot(id);

// An in-flight assistant slot. The id names the row on the wire; the uid is
// the key it keeps for the rest of its life — a settle hands it the
// transcript's own id, a re-attach mints a fresh wire id, and the key must
// survive both.
export function liveSlot(
  nextId: () => string,
): { id: string; uid: string; role: "assistant" } {
  const id = `${LIVE_SLOT}${nextId()}`;
  return { id, uid: id, role: "assistant" };
}

// The settled row IS the in-flight slot: it keeps the key it was minted
// with, or the row remounts at the exact moment the run shows its next tool
// call. The message's own id does not come with it — pi names an entry only
// when it APPENDS it, and a `message_end` frame carries none — so the row
// keeps a minted id until a snapshot replaces it, and until then its
// reasoning is one branch read away (see `isSettledLiveId`).
export function settled(slot: Row, row: Msg): Row {
  return slot.uid ? { ...row, uid: slot.uid } : row;
}

// The rest of what the stream mints as rows land: a tool result (its
// identity IS the call it answers, so `attach` carries it back under this
// prefix when the snapshot was read before pi appended the entry), a user
// row, a compaction marker, and the row a `message_end` produced.
export const LIVE_RESULT = `${LIVE_PREFIX}t-`;
export const LIVE_USER = `${LIVE_PREFIX}u-`;
export const LIVE_COMPACT = `${LIVE_PREFIX}c-`;
export const LIVE_END = `${LIVE_PREFIX}end-`;

// The per-role ordinal a panel's open state is counted by: entries are only
// appended after a settled message, so it does not move for its life, and a
// list index would not survive a tool result landing under it.
export function roleOrdinals(msgs: Row[]): number[] {
  const seen: Record<string, number> = {};
  return msgs.map((m) => {
    const o = seen[m.role] ?? 0;
    seen[m.role] = o + 1;
    return o;
  });
}

// Where the row whose "__tail__" panel state we are holding has got to.
//   >= 0   the row's index: it is still here and no longer the tail, so its
//          state carries to its content key. It does NOT have to be an
//          assistant and it does NOT have to be LAST — a tool result landing
//          between a settle and the next turn moves the tail off the message
//          in the very frame the message settles.
//   -1     gone: a compaction removed it, and keeping the state would hold a
//          category on the wire for a panel that does not exist.
//   -2     the row at that ordinal IS the tail, under a key this list does
//          not carry (a re-attach hands it the transcript's own id): its
//          state already rides "__tail__". The ordinal cannot tell a
//          re-identified row from a different one that took its place.
export function tailCarryTarget(
  msgs: Row[],
  prev: { key: string; ord: number },
  tailKey: string | null,
): number {
  const here = msgs.findIndex((x) => rowKey(x) === prev.key);
  if (here >= 0) return here;
  // nothing is ever inserted before a settled message, so when the key is
  // gone the ordinal still says which row it is
  const ords = roleOrdinals(msgs);
  for (let i = msgs.length - 1; i >= 0; i--) {
    if (msgs[i].role === "assistant" && ords[i] === prev.ord) {
      return rowKey(msgs[i]) === tailKey ? -2 : i;
    }
  }
  return -1;
}

// A re-attach cannot carry the in-flight message (pi persists it only on
// completion, so the snapshot has no copy of it): it goes back on the wire
// under a fresh id and keeps its key.
export function recarry(row: Row, nextId: () => string): Row {
  return { ...row, id: `${LIVE_SLOT}${nextId()}` };
}

// ---- the wire shapes this module reads ------------------------------ #
// pi's records, as far as the projection leaves them: every field is
// `unknown`, because a withheld body arrives as `{}` plus its size and
// nothing about a record may be trusted until narrowed.

interface WirePart {
  type?: unknown;
  text?: unknown;
  data?: unknown;
  mimeType?: unknown;
}

// a tool output: a bare string, an envelope, or a list of parts
interface WireResult {
  content?: unknown;
  content_chars?: unknown;
  content_omitted?: unknown;
}

// pi's message_end for a toolResult
interface WireToolResult extends WireResult {
  role?: unknown;
  toolCallId?: unknown;
  toolName?: unknown;
  isError?: unknown;
  timestamp?: unknown;
  // the projection's meters, and the marker saying the bytes are not there
  images?: unknown;
  images_omitted?: unknown;
}

// an image part with its bytes
interface WireImage extends WirePart {
  data: string;
}

// the text of a tool output: a bare string, or the text parts of its
// content — the same filter the server applies (content.py's _result_text,
// transcript.py's entry_to_message), down to a part whose text is not a
// string counting for nothing on both sides
export function resultText(r: WireResult | null | undefined): string {
  if (!r) return "";
  const c = r.content;
  if (typeof c === "string") return c;
  if (Array.isArray(c))
    return (c as WirePart[])
      .filter((p) => p.type === "text" && typeof p.text === "string")
      .map((p) => p.text as string)
      .join("");
  return "";
}

// The decoded size of a base64 body, without decoding it — the client's
// mirror of content.py's _b64_bytes. The vectors are pinned server-side in
// test_image_meter_counts_padding_the_way_base64_decodes.
export function b64Bytes(data: string): number {
  const pad = data.split("=").length - 1; // _b64_bytes counts '=' the same way
  return Math.max(0, Math.floor(data.length / 4) * 3 - pad);
}

// the parts a content carries: a bare block, a list, or nothing
function partsOf(content: unknown): WirePart[] {
  if (Array.isArray(content)) return content as WirePart[];
  return content && typeof content === "object" ? [content as WirePart] : [];
}

// the image parts a content carries verbatim — the body arrived
function imageParts(content: unknown): WireImage[] {
  return partsOf(content).filter(
    (p): p is WireImage =>
      p.type === "image" && typeof p.data === "string" && p.data !== "",
  );
}

// The pictures a tool output carried: pi's own parts when this subscriber
// asked for tool bodies, else the size-only manifest the projection left
// under `meters`. Two carriers: a record's `result.content` and a
// toolResult message's own `content`.
export function outputImages(
  content: unknown,
  meters?: unknown,
): ToolImage[] | undefined {
  const imgs = imageParts(content).map((p) => ({
    mime:
      (typeof p.mimeType === "string" && p.mimeType) ||
      "application/octet-stream",
    bytes: b64Bytes(p.data),
    data: p.data,
  }));
  if (imgs.length) return imgs;
  return Array.isArray(meters) && meters.length
    ? (meters as ToolImage[])
    : undefined;
}

export function toolImages(d: unknown): ToolImage[] | undefined {
  if (!d || typeof d !== "object") return undefined;
  const rec = d as { result?: WireResult; images?: unknown };
  return outputImages(rec.result?.content, rec.images);
}

// A tool result's row, from pi's own message_end for it. Field for field the
// snapshot's copy of the same entry — see the module header — except for the
// three a live row cannot have: an entry id it does not hold yet, a parent it
// is not under, and the entry's own timestamp (pi mints that when it APPENDS
// the entry, a moment after the message was built). Null without the call it
// answers: that id is the row's identity — its key, its panel's open state,
// the dedup against a redelivery.
export function toolResultRow(
  id: string,
  message: WireToolResult | null | undefined,
): Msg | null {
  const toolCallId = message?.toolCallId;
  if (typeof toolCallId !== "string" || !toolCallId) return null;
  const content = message?.content;
  // a withheld body arrives as {} plus its size (content.py): the row then
  // carries the size and no text, exactly as the snapshot's copy does
  const withheld = message?.content_omitted === true;
  const text = resultText({ content });
  const ts = message?.timestamp;
  const images = outputImages(content, message?.images);
  // the meters only exist where the body was withheld (an image-only
  // output withholds too, with no text marker to show for it): the marker
  // rides as the snapshot's copy carries it
  const metersOnly = images !== undefined && !imageParts(content).length;
  const chars = message?.content_chars;
  return {
    id,
    parent_id: null,
    // null when the stamp is not pi's own epoch number: the entry's is
    // written a moment later and the two are NOT the same instant, so this
    // is a best-effort label and nothing renders it (see rows.test.ts)
    timestamp: typeof ts === "number" ? new Date(ts).toISOString() : null,
    role: "tool_result",
    text,
    thinking: "",
    thinking_signature: "",
    tool_calls: [],
    tool_call_id: toolCallId,
    tool_name: typeof message?.toolName === "string" ? message.toolName : "",
    is_error: message?.isError === true,
    result: text,
    // a body that arrived leaves no marker behind; a withheld one is
    // claimed by its size — the snapshot's copy of the same entry says
    // the same, key for key
    ...(withheld && typeof chars === "number"
      ? { result_chars: chars, result_omitted: true }
      : {}),
    ...(images
      ? metersOnly
        ? { images, images_omitted: true }
        : { images }
      : {}),
  };
}
