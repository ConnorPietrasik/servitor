import type { Msg, MsgBlock } from "./types";

// The blocks manifest: an assistant message's content parts in pi's
// order. Bodies live in the per-kind accumulators (`text`, `thinking`,
// `tool_calls`) concatenated in manifest order; a block's `chars` is its
// part's size, so a part is sliced out of its accumulator at the
// cumulative offset. The k-th tool block IS the k-th tool call.
//
// Attribution keys on pi's `contentIndex`, never on arrival order: a
// delta or end whose start was lost finds no block and leaves its body
// in the accumulator unattributed, so manifestCovers falls the render
// back to fixed order rather than misplace or drop it. These functions
// mutate the blocks array in place; callers pass a fresh copy.

export function openBlock(
  blocks: MsgBlock[],
  kind: "text" | "thinking" | "tool",
  contentIndex?: number,
) {
  if (
    contentIndex !== undefined &&
    blocks.some((b) => b.index === contentIndex)
  )
    return; // a re-delivered start opens nothing twice
  blocks.push(
    kind === "tool"
      ? { kind, index: contentIndex }
      : { kind, chars: 0, index: contentIndex },
  );
}

export function feedBlock(
  blocks: MsgBlock[],
  kind: "text" | "thinking",
  n: number,
  contentIndex?: number,
) {
  if (!n || contentIndex === undefined) return;
  const i = blockAt(blocks, contentIndex);
  const b = blocks[i];
  if (b && b.kind === kind) blocks[i] = { ...b, chars: b.chars + n };
}

// The settled block's authoritative body replaces THIS block's slice —
// unattributed bytes (a lost start's deltas) sit ahead of every claimed
// tile and survive. `size` is the part's size when the projection
// withheld the body; a present body always wins it. A body no block
// claims stays where its deltas already put it: the manifest then
// under-covers and the render falls back.
export function settleThinking(
  accumulator: string,
  blocks: MsgBlock[],
  contentIndex: number | undefined,
  body: string,
  size?: number,
): string {
  const i = blockAt(blocks, contentIndex);
  const b = blocks[i];
  if (!b || b.kind !== "thinking") return accumulator;
  const before = settleOffset(accumulator, blocks, i, "thinking");
  const end = Math.min(before + b.chars, accumulator.length);
  blocks[i] = { ...b, chars: body ? body.length : size ?? b.chars };
  if (!body) return accumulator;
  return accumulator.slice(0, before) + body + accumulator.slice(end);
}

// text_end's authoritative content: the same slice replacement. With no
// block to claim it, the deltas already stand in the accumulator and
// message_end corrects any remainder.
export function settleText(
  accumulator: string,
  blocks: MsgBlock[],
  contentIndex: number | undefined,
  body: string,
): string {
  const i = blockAt(blocks, contentIndex);
  const b = blocks[i];
  if (!b || b.kind !== "text") return accumulator;
  const before = settleOffset(accumulator, blocks, i, "text");
  const end = Math.min(before + b.chars, accumulator.length);
  blocks[i] = { ...b, chars: body.length };
  return accumulator.slice(0, before) + body + accumulator.slice(end);
}

export function thinkingTotal(blocks: MsgBlock[]): number {
  return blocks.reduce((s, b) => (b.kind === "thinking" ? s + b.chars : s), 0);
}

// A manifest that does not COVER the bodies (a *_start frame lost to a
// gap or eviction left parts unlisted) must not render: the caller falls
// back to fixed order, so a body the accumulators carry is never dropped.
export function manifestCovers(m: Msg, blocks: MsgBlock[]): boolean {
  let textChars = 0;
  let thinkChars = 0;
  let toolBlocks = 0;
  for (const b of blocks) {
    if (b.kind === "text") textChars += b.chars;
    else if (b.kind === "thinking") thinkChars += b.chars;
    else toolBlocks++;
  }
  if (m.text && textChars < m.text.length) return false;
  if (m.thinking && thinkChars < m.thinking.length) return false;
  return toolBlocks >= m.tool_calls.length;
}

// The render's manifest decision in one place: pi's part order when the
// manifest covers the bodies, else the fixed order.
export function manifestFor(m: Msg): MsgBlock[] | null {
  return m.role === "assistant" &&
    m.blocks &&
    m.blocks.length > 0 &&
    manifestCovers(m, m.blocks)
    ? m.blocks
    : null;
}

// How many thinking panels the render offers: one per thinking block on
// the manifest path, one total on the fallback.
export function thinkingPanels(m: Msg): number {
  const manifest = manifestFor(m);
  if (manifest)
    return manifest.filter((b) => b.kind === "thinking").length;
  return m.thinking || m.thinking_omitted ? 1 : 0;
}

function blockAt(blocks: MsgBlock[], contentIndex?: number): number {
  return contentIndex === undefined
    ? -1
    : blocks.findIndex((b) => b.index === contentIndex);
}

// The offset of the i-th block's slice: the unattributed bytes sit ahead
// of every claimed tile (arrival order), then the per-kind chars of the
// blocks before it.
function settleOffset(
  accumulator: string,
  blocks: MsgBlock[],
  i: number,
  kind: "text" | "thinking",
): number {
  let claimed = 0;
  for (const b of blocks) if (b.kind === kind) claimed += b.chars;
  let before = Math.max(0, accumulator.length - claimed);
  for (let j = 0; j < i; j++) {
    const p = blocks[j];
    if (p.kind === kind) before += p.chars;
  }
  return before;
}