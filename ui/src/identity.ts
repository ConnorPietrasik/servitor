// Row identity, for the one place a fingerprint stands in for an id: the
// live-event dedup (a message_end racing the snapshot that already carries
// the same message — events carry no entry ids).
//
// It must cover every field that distinguishes two rows or it merges them.
// The tool calls (name + id) are the ones that bite: an assistant turn of
// only tool calls — no text, no thinking, the usual shape of a tool turn —
// would otherwise fingerprint as the empty message and every tool turn after
// the first would dedup away. Their ARGUMENTS do not belong: they are
// projected, so a fingerprint that read them would disagree across
// projections and stop deduping at all.
//
// The fields are joined as one JSON array, never as a delimited string: a
// call id or an answer may legally contain the separator.

import { charCount } from "./format";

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
    m.thinking,
    charCount(m.thinking) || m.thinking_chars || 0,
    calls,
  ]);
}
