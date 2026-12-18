// Row identity, for the places a fingerprint stands in for an id: the
// live-event dedup and the branch swap's carry. A `message_end` races the
// snapshot that already carries the same message, and events carry no entry
// ids — so identity has to come from the row itself.
//
// It must cover every field that distinguishes two rows or it merges them.
// The tool calls (name + id) are the ones that bite: an assistant turn of
// only tool calls — no text, no thinking, the usual shape of a tool turn —
// would otherwise fingerprint as the empty message and every tool turn after
// the first would dedup away. Nothing PROJECTED belongs here, or the two
// forms of ONE row disagree and it lands twice: a call's ARGUMENTS, and a
// reasoning body — each read as the SIZE a lean subscriber is given instead
// of the bytes.
//
// The fields are joined as one JSON array, never as a delimited string: a
// call id or an answer may legally contain the separator.

import { charCount } from "./format";

// A short, stable hash of a string: collision-resistant, not unique —
// callers pair it with something that disambiguates twins. It backs the two
// content-derived keys (a scroll pin's anchor, a row's panel key), so it
// lives here rather than beside either caller.
export function fnv1a(s: string): number {
  let h = 0x811c9dc5;
  for (let i = 0; i < s.length; i++) {
    h ^= s.charCodeAt(i);
    h = Math.imul(h, 0x01000193);
  }
  return h >>> 0;
}

export function fp(m: {
  role: string;
  text: string;
  thinking: string;
  thinking_chars?: number;
  tool_calls?: { id?: string; name?: string }[];
}): string {
  const calls = (m.tool_calls ?? []).map((t) => [t.name, t.id]);
  return JSON.stringify([
    m.role,
    m.text,
    charCount(m.thinking) || m.thinking_chars || 0,
    calls,
  ]);
}
